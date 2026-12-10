import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from hermes_db.enums import (
    ArticleBodySource,
    IngestStatus,
    RejectStage,
    SourceFetchPolicy,
)
from hermes_db.models.article import Article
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


class ArticleService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert_ledger_rows(self, rows: Sequence[ArticleLedgerRow]) -> int:
        if not rows:
            return 0
        stmt = (
            pg_insert(Article)
            .values(list(rows))
            .on_conflict_do_nothing()
            .returning(Article.id)
        )
        result = await self._session.execute(stmt)
        return len(result.scalars().all())

    async def article_url_exists(self, url: str) -> bool:
        stmt = select(Article.id).where(Article.url == url).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def create_article(
        self,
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
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def find_by_url(self, url: str) -> Article | None:
        stmt = select(Article).where(Article.url == url).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def find_by_content_hash(self, content_hash: str) -> Article | None:
        stmt = select(Article).where(Article.content_hash == content_hash).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def set_ingest_status(
        self,
        article_ids: Sequence[uuid.UUID],
        status: IngestStatus,
    ) -> int:
        if not article_ids:
            return 0
        stmt = (
            update(Article)
            .where(Article.id.in_(article_ids))
            .values(ingest_status=status)
        )
        result = await self._session.execute(stmt)
        if isinstance(result, CursorResult):
            return result.rowcount
        return 0

    async def assign_event(
        self,
        article_ids: Sequence[uuid.UUID],
        event_id: uuid.UUID,
    ) -> int:
        if not article_ids:
            return 0
        stmt = (
            update(Article).where(Article.id.in_(article_ids)).values(event_id=event_id)
        )
        result = await self._session.execute(stmt)
        if isinstance(result, CursorResult):
            return result.rowcount
        return 0

    async def clear_event_members(self, event_id: uuid.UUID) -> int:
        stmt = update(Article).where(Article.event_id == event_id).values(event_id=None)
        result = await self._session.execute(stmt)
        if isinstance(result, CursorResult):
            return result.rowcount
        return 0

    async def list_event_articles(self, event_id: uuid.UUID) -> list[Article]:
        stmt = (
            select(Article)
            .where(Article.event_id == event_id)
            .order_by(Article.published_at.asc().nulls_last(), Article.id.asc())
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_by_ingest_status(
        self,
        status: IngestStatus,
        *,
        limit: int = 100,
    ) -> list[Article]:
        stmt = (
            select(Article)
            .where(Article.ingest_status == status)
            .order_by(Article.ingested_at.asc())
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def load_for_analysis(
        self,
        article_ids: Sequence[uuid.UUID],
    ) -> list[AnalysisArticle]:
        if not article_ids:
            return []
        stmt = (
            select(Article)
            .where(Article.id.in_(article_ids))
            .options(selectinload(Article.source))
        )
        result = await self._session.execute(stmt)
        snapshots: list[AnalysisArticle] = []
        for article in result.scalars().all():
            source = article.source
            snapshots.append(
                AnalysisArticle(
                    id=article.id,
                    title=article.title,
                    url=article.url,
                    feed_summary=article.feed_summary,
                    published_at=article.published_at,
                    language=article.language,
                    attempt_count=article.attempt_count,
                    family_id=article.family_id,
                    source_name=source.name if source else None,
                    source_slug=source.slug if source else None,
                    source_origin_group=source.origin_group if source else None,
                    fetch_policy=(
                        source.fetch_policy
                        if source
                        else SourceFetchPolicy.SUMMARY_ONLY
                    ),
                    paywall=source.paywall if source else True,
                )
            )
        return snapshots

    async def save_text(
        self,
        article_id: uuid.UUID,
        *,
        body_source: ArticleBodySource | None,
        body_simhash: str | None,
        title_simhash: str | None,
        word_count: int,
        input_quality: float,
        fetch_http_status: int | None,
    ) -> None:
        stmt = (
            update(Article)
            .where(Article.id == article_id)
            .values(
                body_source=body_source,
                body_simhash=body_simhash,
                title_simhash=title_simhash,
                word_count=word_count,
                input_quality=input_quality,
                fetch_http_status=fetch_http_status,
            )
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(stmt)

    async def save_embedding(
        self,
        article_id: uuid.UUID,
        *,
        model: str,
        embedding: Sequence[float],
        input_hash: str,
    ) -> None:
        stmt = (
            update(Article)
            .where(Article.id == article_id)
            .values(
                embedding=list(embedding),
                embedding_model=model,
                embedding_input_hash=input_hash,
            )
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(stmt)

    async def finalize(
        self,
        article_id: uuid.UUID,
        *,
        status: IngestStatus,
        reject_stage: RejectStage | None = None,
        reject_reason: str | None = None,
        error: str | None = None,
    ) -> None:
        rejected = status == IngestStatus.REJECTED
        stmt = (
            update(Article)
            .where(Article.id == article_id)
            .values(
                ingest_status=status,
                claimed_at=None,
                claimed_by=None,
                last_error=error,
                reject_stage=reject_stage if rejected else None,
                reject_reason=reject_reason if rejected else None,
                rejected_at=func.now() if rejected else None,
            )
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(stmt)
