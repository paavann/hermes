from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from sqlalchemy import case, column, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import (
    ArticleBodySource,
    IngestStatus,
    RejectStage,
    SourceFetchPolicy,
)
from hermes_db.models.articles.article import Article
from hermes_db.queries.articles._values import typed_values
from hermes_db.utils.datetime import ensure_utc


logger = logging.getLogger(__name__)


class ArticleLedgerRow(TypedDict):
    source_id: uuid.UUID
    title: str
    url: str
    canonical_url: str
    canonical_url_hash: str
    feed_summary: str | None
    published_at: datetime | None
    language: str | None


@dataclass(frozen=True, slots=True)
class AnalysisArticle:
    id: uuid.UUID
    title: str
    url: str
    feed_summary: str | None
    published_at: datetime | None
    language: str | None
    attempt_count: int
    family_id: uuid.UUID | None
    source_name: str | None
    source_slug: str | None
    source_origin_group: str | None
    fetch_policy: SourceFetchPolicy
    paywall: bool


@dataclass(frozen=True, slots=True)
class ArticleTextUpdate:
    article_id: uuid.UUID
    body_source: ArticleBodySource | None
    body_simhash: str | None
    title_simhash: str | None
    word_count: int
    input_quality: float
    fetch_http_status: int | None


@dataclass(frozen=True, slots=True)
class ArticleEmbeddingUpdate:
    article_id: uuid.UUID
    model: str
    embedding: Sequence[float]
    input_hash: str


@dataclass(frozen=True, slots=True)
class ArticleFinalization:
    article_id: uuid.UUID
    status: IngestStatus
    reject_stage: RejectStage | None = None
    reject_reason: str | None = None
    error: str | None = None


async def insert_ledger_rows(
    session: AsyncSession,
    rows: Sequence[ArticleLedgerRow],
) -> int:
    """Bulk-insert newly ingested article rows, ignoring canonical URL conflicts."""
    if not rows:
        return 0
    stmt = (
        pg_insert(Article)
        .values(list(rows))
        .on_conflict_do_nothing()
        .returning(Article.id)
    )
    result = await session.execute(stmt)
    return len(result.scalars().all())


async def article_url_exists(session: AsyncSession, url: str) -> bool:
    """Return True if an article with the given URL already exists."""
    stmt = select(Article.id).where(Article.url == url).limit(1)
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


async def create_article(
    session: AsyncSession,
    *,
    title: str,
    url: str,
    event_id: uuid.UUID | None = None,
    source_id: uuid.UUID | None = None,
    published_at: datetime | None = None,
    canonical_url: str | None = None,
    canonical_url_hash: str | None = None,
    thumbnail_url: str | None = None,
    feed_summary: str | None = None,
    content_hash: str | None = None,
    title_simhash: str | None = None,
    language: str | None = None,
    ingest_status: IngestStatus = IngestStatus.NEW,
) -> Article | None:
    """Insert a single article with conflict-ignore, returning it if inserted."""
    stmt = (
        pg_insert(Article)
        .values(
            event_id=event_id,
            source_id=source_id,
            title=title,
            url=url,
            published_at=(
                ensure_utc(published_at) if published_at is not None else None
            ),
            canonical_url=canonical_url,
            canonical_url_hash=canonical_url_hash,
            thumbnail_url=thumbnail_url,
            feed_summary=feed_summary,
            content_hash=content_hash,
            title_simhash=title_simhash,
            language=language,
            ingest_status=ingest_status,
        )
        .on_conflict_do_nothing()
        .returning(Article)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def find_by_url(session: AsyncSession, url: str) -> Article | None:
    """Look up an article by exact URL."""
    stmt = select(Article).where(Article.url == url).limit(1)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def find_by_content_hash(
    session: AsyncSession,
    content_hash: str,
) -> Article | None:
    """Look up an article by content hash."""
    stmt = select(Article).where(Article.content_hash == content_hash).limit(1)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def set_ingest_status(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
    status: IngestStatus,
) -> int:
    """Update ingest_status for the given article IDs."""
    if not article_ids:
        return 0
    stmt = (
        update(Article)
        .where(Article.id.in_(article_ids))
        .values(ingest_status=status)
    )
    result = await session.execute(stmt)
    if isinstance(result, CursorResult):
        return result.rowcount
    return 0


async def assign_event(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
    event_id: uuid.UUID,
) -> int:
    """Set event_id on the given articles."""
    if not article_ids:
        return 0
    stmt = (
        update(Article).where(Article.id.in_(article_ids)).values(event_id=event_id)
    )
    result = await session.execute(stmt)
    if isinstance(result, CursorResult):
        return result.rowcount
    return 0


async def clear_event_members(session: AsyncSession, event_id: uuid.UUID) -> int:
    """Unlink all articles belonging to the given event."""
    stmt = update(Article).where(Article.event_id == event_id).values(event_id=None)
    result = await session.execute(stmt)
    if isinstance(result, CursorResult):
        return result.rowcount
    return 0


async def list_event_articles(
    session: AsyncSession,
    event_id: uuid.UUID,
) -> list[Article]:
    """List articles assigned to an event ordered by publication time."""
    stmt = (
        select(Article)
        .where(Article.event_id == event_id)
        .order_by(Article.published_at.asc().nulls_last(), Article.id.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_by_ingest_status(
    session: AsyncSession,
    status: IngestStatus,
    *,
    limit: int = 100,
) -> list[Article]:
    """List oldest articles in the given ingest status."""
    stmt = (
        select(Article)
        .where(Article.ingest_status == status)
        .order_by(Article.ingested_at.asc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def save_texts(
    session: AsyncSession,
    rows: Sequence[ArticleTextUpdate],
) -> None:
    """Persist transient-text metadata for a batch of articles."""
    if not rows:
        return
    v = typed_values(
        "article_texts",
        (
            column("article_id", Article.id.type),
            Article.body_source,
            Article.body_simhash,
            Article.title_simhash,
            Article.word_count,
            Article.input_quality,
            Article.fetch_http_status,
        ),
        [
            (
                row.article_id,
                row.body_source,
                row.body_simhash,
                row.title_simhash,
                row.word_count,
                row.input_quality,
                row.fetch_http_status,
            )
            for row in rows
        ],
    )
    await session.execute(
        update(Article)
        .where(Article.id == v.c.article_id)
        .values(
            body_source=v.c.body_source,
            body_simhash=v.c.body_simhash,
            title_simhash=v.c.title_simhash,
            word_count=v.c.word_count,
            input_quality=v.c.input_quality,
            fetch_http_status=v.c.fetch_http_status,
        )
        .execution_options(synchronize_session=False)
    )


async def save_embeddings(
    session: AsyncSession,
    rows: Sequence[ArticleEmbeddingUpdate],
) -> None:
    """Persist embedding vectors and metadata for a batch of articles."""
    if not rows:
        return
    v = typed_values(
        "article_embeddings",
        (
            column("article_id", Article.id.type),
            Article.embedding_model,
            Article.embedding,
            Article.embedding_input_hash,
        ),
        [
            (
                row.article_id,
                row.model,
                list(row.embedding),
                row.input_hash,
            )
            for row in rows
        ],
    )
    await session.execute(
        update(Article)
        .where(Article.id == v.c.article_id)
        .values(
            embedding=v.c.embedding,
            embedding_model=v.c.embedding_model,
            embedding_input_hash=v.c.embedding_input_hash,
        )
        .execution_options(synchronize_session=False)
    )


async def finalize_articles(
    session: AsyncSession,
    rows: Sequence[ArticleFinalization],
) -> None:
    """Finalize ingest status and clear in-flight claim metadata in one batch."""
    if not rows:
        return
    v = typed_values(
        "article_finalizations",
        (
            column("article_id", Article.id.type),
            Article.ingest_status,
            Article.reject_stage,
            Article.reject_reason,
            Article.last_error,
        ),
        [
            (
                row.article_id,
                row.status,
                row.reject_stage if row.status == IngestStatus.REJECTED else None,
                row.reject_reason if row.status == IngestStatus.REJECTED else None,
                row.error,
            )
            for row in rows
        ],
    )
    await session.execute(
        update(Article)
        .where(Article.id == v.c.article_id)
        .values(
            ingest_status=v.c.ingest_status,
            claimed_at=None,
            claimed_by=None,
            last_error=v.c.last_error,
            reject_stage=v.c.reject_stage,
            reject_reason=v.c.reject_reason,
            rejected_at=case(
                (v.c.ingest_status == IngestStatus.REJECTED.value, func.now()),
                else_=None,
            ),
        )
        .execution_options(synchronize_session=False)
    )
