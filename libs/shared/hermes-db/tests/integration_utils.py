"""Shared helpers for tests that need a disposable migrated database."""

import os
import uuid
from collections.abc import Sequence

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_family import ArticleFamily
from hermes_db.models.events.event import Event
from hermes_db.models.source import Source


def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set; skipping database integration test.")
    return url


def make_engine() -> AsyncEngine:
    return create_async_engine(
        database_url(),
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )


async def require_schema(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        exists = bool(
            await conn.scalar(
                text(
                    "SELECT to_regclass('public.articles') IS NOT NULL "
                    "AND to_regclass('public.events') IS NOT NULL "
                    "AND to_regclass('public.event_members') IS NOT NULL "
                    "AND to_regclass('public.article_labels') IS NOT NULL "
                    "AND to_regclass('public.article_families') IS NOT NULL "
                    "AND to_regclass('public.sources') IS NOT NULL "
                    "AND to_regclass('public.cluster_decisions') IS NOT NULL "
                    "AND EXISTS ("
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "AND table_name = 'events' "
                    "AND column_name = 'member_hash'"
                    ")"
                )
            )
        )
    if not exists:
        pytest.skip(
            "integration database is not migrated; run alembic upgrade head first."
        )


async def cleanup_cluster_rows(
    engine: AsyncEngine,
    *,
    article_ids: Sequence[uuid.UUID] = (),
    event_ids: Sequence[uuid.UUID] = (),
    family_ids: Sequence[uuid.UUID] = (),
    source_ids: Sequence[uuid.UUID] = (),
) -> None:
    """Delete test-owned cluster rows in foreign-key-safe order."""
    if not (article_ids or event_ids or family_ids or source_ids):
        return
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        if article_ids:
            await session.execute(delete(Article).where(Article.id.in_(article_ids)))
        if event_ids:
            await session.execute(delete(Event).where(Event.id.in_(event_ids)))
        if family_ids:
            await session.execute(
                delete(ArticleFamily).where(ArticleFamily.id.in_(family_ids))
            )
        if source_ids:
            await session.execute(delete(Source).where(Source.id.in_(source_ids)))
        await session.commit()
