from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import column, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import IngestStatus, SourceFetchPolicy
from hermes_db.models.articles.article import Article
from hermes_db.models.source import Source
from hermes_db.queries.articles._values import typed_values
from hermes_db.queries.articles.article import AnalysisArticle


MAX_ERROR_CHARS = 2000


@dataclass(frozen=True, slots=True)
class ArticleFailure:
    article_id: uuid.UUID
    attempt_count: int
    error: str


async def claim_for_analysis(
    session: AsyncSession,
    *,
    status: IngestStatus,
    limit: int,
    worker_id: str,
    max_attempts: int,
) -> list[AnalysisArticle]:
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
    claimed = (
        update(Article)
        .where(Article.id.in_(candidates))
        .values(
            ingest_status=IngestStatus.ANALYZING,
            claimed_at=func.now(),
            claimed_by=worker_id,
            attempt_count=Article.attempt_count + 1,
            last_error=None,
        )
        .returning(
            Article.id,
            Article.title,
            Article.url,
            Article.feed_summary,
            Article.published_at,
            Article.language,
            Article.attempt_count,
            Article.family_id,
            Article.source_id,
        )
        .cte("claimed")
    )
    stmt = (
        select(
            claimed.c.id,
            claimed.c.title,
            claimed.c.url,
            claimed.c.feed_summary,
            claimed.c.published_at,
            claimed.c.language,
            claimed.c.attempt_count,
            claimed.c.family_id,
            Source.name.label("source_name"),
            Source.slug.label("source_slug"),
            Source.origin_group.label("source_origin_group"),
            Source.fetch_policy,
            Source.paywall,
        )
        .select_from(claimed.outerjoin(Source, Source.id == claimed.c.source_id))
        .order_by(
            claimed.c.published_at.desc().nulls_last(),
            claimed.c.id.asc(),
        )
        .execution_options(synchronize_session=False)
    )
    rows = (await session.execute(stmt)).all()
    return [
        AnalysisArticle(
            id=row.id,
            title=row.title,
            url=row.url,
            feed_summary=row.feed_summary,
            published_at=row.published_at,
            language=row.language,
            attempt_count=row.attempt_count,
            family_id=row.family_id,
            source_name=row.source_name,
            source_slug=row.source_slug,
            source_origin_group=row.source_origin_group,
            fetch_policy=(
                row.fetch_policy
                if row.fetch_policy is not None
                else SourceFetchPolicy.SUMMARY_ONLY
            ),
            paywall=row.paywall if row.paywall is not None else True,
        )
        for row in rows
    ]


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


async def fail_many(
    session: AsyncSession,
    failures: Sequence[ArticleFailure],
    *,
    max_attempts: int,
) -> tuple[int, int]:
    """Requeue or fail articles based on attempt_count; return retry/terminal counts."""
    if not failures:
        return 0, 0
    rows: list[tuple[uuid.UUID, IngestStatus, str]] = []
    retries = 0
    terminal = 0
    for item in failures:
        status = (
            IngestStatus.NEW
            if item.attempt_count < max_attempts
            else IngestStatus.FAILED
        )
        if status == IngestStatus.NEW:
            retries += 1
        else:
            terminal += 1
        rows.append((item.article_id, status, item.error[:MAX_ERROR_CHARS]))
    v = typed_values(
        "article_failures",
        (
            column("article_id", Article.id.type),
            column("ingest_status", Article.ingest_status.type),
            column("last_error", Article.last_error.type),
        ),
        rows,
    )
    await session.execute(
        update(Article)
        .where(Article.id == v.c.article_id)
        .values(
            ingest_status=v.c.ingest_status,
            claimed_at=None,
            claimed_by=None,
            last_error=v.c.last_error,
        )
        .execution_options(synchronize_session=False)
    )
    return retries, terminal


async def release(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
) -> int:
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
