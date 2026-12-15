from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import IngestStatus
from hermes_db.models.articles.article import Article


def _claim_update_stmt(
    *,
    status: IngestStatus,
    limit: int,
    worker_id: str,
    max_attempts: int,
):
    if limit <= 0:
        raise ValueError("claim limit must be positive.")
    candidates = (
        select(Article.id)
        .where(Article.ingest_status == status)
        .where(Article.attempt_count < max_attempts)
        .order_by(
            Article.published_at.desc().nulls_last(), Article.ingested_at.desc()
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    return (
        update(Article)
        .where(Article.id.in_(candidates))
        .values(
            ingest_status=IngestStatus.ANALYZING,
            claimed_at=func.now(),
            claimed_by=worker_id,
            attempt_count=Article.attempt_count + 1,
            last_error=None,
        )
        .execution_options(synchronize_session=False)
    )


async def claim(
    session: AsyncSession,
    *,
    status: IngestStatus,
    limit: int,
    worker_id: str,
    max_attempts: int,
) -> list[Article]:
    """Claim a batch of articles for processing using SKIP LOCKED."""
    stmt = _claim_update_stmt(
        status=status,
        limit=limit,
        worker_id=worker_id,
        max_attempts=max_attempts,
    ).returning(Article)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def claim_ids(
    session: AsyncSession,
    *,
    status: IngestStatus,
    limit: int,
    worker_id: str,
    max_attempts: int,
) -> list[uuid.UUID]:
    """Claim a batch of article IDs for processing using SKIP LOCKED."""
    stmt = _claim_update_stmt(
        status=status,
        limit=limit,
        worker_id=worker_id,
        max_attempts=max_attempts,
    ).returning(Article.id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def mark(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
    status: IngestStatus,
    *,
    error: str | None = None,
) -> int:
    """Update ingest_status and clear active claim metadata."""
    ids = list(article_ids)
    if not ids:
        return 0
    stmt = (
        update(Article)
        .where(Article.id.in_(ids))
        .values(
            ingest_status=status,
            claimed_at=None,
            claimed_by=None,
            last_error=error,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    if isinstance(result, CursorResult):
        return result.rowcount
    return 0


async def fail_id(
    session: AsyncSession,
    *,
    article_id: uuid.UUID,
    attempt_count: int,
    error: str,
    max_attempts: int,
) -> IngestStatus:
    """Requeue or terminally fail an article based on attempt_count."""
    status = (
        IngestStatus.NEW if attempt_count < max_attempts else IngestStatus.FAILED
    )
    await mark(session, [article_id], status, error=error)
    return status


async def fail(
    session: AsyncSession,
    article: Article,
    error: str,
    *,
    max_attempts: int,
) -> IngestStatus:
    """Requeue or terminally fail an Article instance based on attempt_count."""
    return await fail_id(
        session,
        article_id=article.id,
        attempt_count=article.attempt_count,
        error=error,
        max_attempts=max_attempts,
    )


async def release(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
) -> int:
    """Release in-flight ANALYZING claims back to NEW without counting an attempt."""
    ids = list(article_ids)
    if not ids:
        return 0
    stmt = (
        update(Article)
        .where(Article.id.in_(ids))
        .where(Article.ingest_status == IngestStatus.ANALYZING)
        .values(
            ingest_status=IngestStatus.NEW,
            claimed_at=None,
            claimed_by=None,
            last_error=None,
            attempt_count=func.greatest(Article.attempt_count - 1, 0),
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    if isinstance(result, CursorResult):
        return result.rowcount
    return 0


async def requeue_stale(
    session: AsyncSession,
    *,
    older_than: datetime,
    limit: int,
    max_attempts: int,
) -> tuple[int, int]:
    """Return abandoned ANALYZING claims to NEW or mark them FAILED."""
    stmt = (
        select(Article.id, Article.attempt_count)
        .where(Article.ingest_status == IngestStatus.ANALYZING)
        .where(
            or_(
                Article.claimed_at.is_(None),
                Article.claimed_at < older_than,
            )
        )
        .order_by(Article.claimed_at.asc().nulls_first())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    rows = (await session.execute(stmt)).all()
    requeue_ids = [row.id for row in rows if row.attempt_count < max_attempts]
    failed_ids = [row.id for row in rows if row.attempt_count >= max_attempts]
    if requeue_ids:
        await mark(
            session,
            requeue_ids,
            IngestStatus.NEW,
            error="stale claim requeued.",
        )
    if failed_ids:
        await mark(
            session,
            failed_ids,
            IngestStatus.FAILED,
            error="stale claim exhausted retries.",
        )
    return len(requeue_ids), len(failed_ids)


async def status_counts(session: AsyncSession) -> dict[IngestStatus, int]:
    """Count articles grouped by IngestStatus."""
    stmt = select(Article.ingest_status, func.count(Article.id)).group_by(
        Article.ingest_status
    )
    rows = (await session.execute(stmt)).all()
    return {IngestStatus(status): count for status, count in rows}


async def count_stale(session: AsyncSession, *, older_than: datetime) -> int:
    """Count ANALYZING articles whose claims are older than the threshold."""
    stmt = (
        select(func.count(Article.id))
        .where(Article.ingest_status == IngestStatus.ANALYZING)
        .where(
            or_(
                Article.claimed_at.is_(None),
                Article.claimed_at < older_than,
            )
        )
    )
    count = await session.scalar(stmt)
    return int(count or 0)
