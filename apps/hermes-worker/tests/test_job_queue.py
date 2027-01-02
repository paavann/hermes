"""Unit and integration tests for the article claim queue."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from hermes_db.enums import IngestStatus, SourceFetchPolicy
from hermes_db.models.articles.article import Article
from hermes_db.queries.articles import AnalysisArticle, ArticleFailure, queue
from sqlalchemy import delete, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.integration_utils import make_engine, require_schema


def _article(
    suffix: str,
    *,
    status: IngestStatus = IngestStatus.NEW,
    claimed_at: datetime | None = None,
    attempt_count: int = 0,
) -> Article:
    unique = uuid.uuid4().hex
    return Article(
        title=f"Queue test {suffix}",
        url=f"https://example.com/{suffix}-{unique}",
        published_at=datetime.now(UTC),
        ingest_status=status,
        claimed_at=claimed_at,
        attempt_count=attempt_count,
    )


class TestClaimForAnalysis:
    def test_uses_skip_locked_cte_left_join_and_maps_snapshots(self) -> None:
        id1, id2 = uuid.uuid4(), uuid.uuid4()
        now = datetime.now(UTC)
        rows = [
            SimpleNamespace(
                id=id1,
                title="Story 1",
                url="https://example.com/1",
                feed_summary="Summary 1",
                published_at=now,
                language="en",
                attempt_count=1,
                family_id=None,
                source_name="Example News",
                source_slug="example-news",
                source_origin_group="example",
                fetch_policy=SourceFetchPolicy.FULL_TEXT,
                paywall=False,
            ),
            SimpleNamespace(
                id=id2,
                title="Story 2",
                url="https://example.com/2",
                feed_summary=None,
                published_at=now,
                language=None,
                attempt_count=1,
                family_id=None,
                source_name=None,
                source_slug=None,
                source_origin_group=None,
                fetch_policy=None,
                paywall=None,
            ),
        ]
        session = AsyncMock()
        result = MagicMock()
        result.all.return_value = rows
        session.execute.return_value = result

        claimed = asyncio.run(
            queue.claim_for_analysis(
                session,
                status=IngestStatus.NEW,
                limit=10,
                worker_id="worker-a",
                max_attempts=3,
            )
        )

        assert claimed == [
            AnalysisArticle(
                id=id1,
                title="Story 1",
                url="https://example.com/1",
                feed_summary="Summary 1",
                published_at=now,
                language="en",
                attempt_count=1,
                family_id=None,
                source_name="Example News",
                source_slug="example-news",
                source_origin_group="example",
                fetch_policy=SourceFetchPolicy.FULL_TEXT,
                paywall=False,
            ),
            AnalysisArticle(
                id=id2,
                title="Story 2",
                url="https://example.com/2",
                feed_summary=None,
                published_at=now,
                language=None,
                attempt_count=1,
                family_id=None,
                source_name=None,
                source_slug=None,
                source_origin_group=None,
                fetch_policy=SourceFetchPolicy.SUMMARY_ONLY,
                paywall=True,
            ),
        ]
        stmt = session.execute.call_args.args[0]
        sql = str(
            stmt.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        assert "WITH claimed AS" in sql
        assert "FOR UPDATE SKIP LOCKED" in sql
        assert "LIMIT 10" in sql
        assert "attempt_count < 3" in sql
        assert "worker-a" in sql
        assert "ANALYZING" in sql
        assert "LEFT OUTER JOIN sources" in sql

    def test_rejects_non_positive_limit(self) -> None:
        session = AsyncMock()
        with pytest.raises(ValueError, match="claim limit"):
            asyncio.run(
                queue.claim_for_analysis(
                    session,
                    status=IngestStatus.NEW,
                    limit=0,
                    worker_id="worker-a",
                    max_attempts=3,
                )
            )
        session.execute.assert_not_awaited()


class TestFailMany:
    def test_empty_input_does_not_query(self) -> None:
        session = AsyncMock()

        assert asyncio.run(queue.fail_many(session, [], max_attempts=3)) == (0, 0)
        session.execute.assert_not_awaited()

    def test_marks_retries_and_terminal_failures_and_truncates_error(self) -> None:
        retry_id = uuid.uuid4()
        terminal_id = uuid.uuid4()
        long_error = "x" * 2500
        session = AsyncMock()

        counts = asyncio.run(
            queue.fail_many(
                session,
                [
                    ArticleFailure(
                        article_id=retry_id,
                        attempt_count=1,
                        error=long_error,
                    ),
                    ArticleFailure(
                        article_id=terminal_id,
                        attempt_count=3,
                        error="permanent failure.",
                    ),
                ],
                max_attempts=3,
            )
        )

        assert counts == (1, 1)
        stmt = session.execute.call_args.args[0]
        sql = str(stmt)
        assert "UPDATE articles SET" in sql
        assert "claimed_at=" in sql
        assert "claimed_by=" in sql
        params = stmt.compile().params
        assert params["claimed_at"] is None
        assert params["claimed_by"] is None
        assert params["param_1"] == retry_id
        assert params["param_2"] == IngestStatus.NEW
        assert params["param_3"] == long_error[:2000]
        assert params["param_4"] == terminal_id
        assert params["param_5"] == IngestStatus.FAILED
        assert params["param_6"] == "permanent failure."


@pytest.mark.integration
def test_claim_skips_rows_held_by_another_worker() -> None:
    async def run() -> None:
        engine = make_engine()
        await require_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ids: list[uuid.UUID] = []
        try:
            async with factory() as session:
                articles = [_article("a"), _article("b"), _article("c")]
                session.add_all(articles)
                await session.commit()
                ids = [article.id for article in articles]

            async with factory() as session:
                first = await queue.claim_for_analysis(
                    session,
                    status=IngestStatus.NEW,
                    limit=2,
                    worker_id="worker-a",
                    max_attempts=3,
                )
                await session.commit()

            async with factory() as session:
                second = await queue.claim_for_analysis(
                    session,
                    status=IngestStatus.NEW,
                    limit=2,
                    worker_id="worker-b",
                    max_attempts=3,
                )
                await session.commit()

            first_ids = {article.id for article in first}
            second_ids = {article.id for article in second}
            assert len(first_ids) == 2
            assert len(second_ids) == 1
            assert first_ids.isdisjoint(second_ids)

            async with factory() as session:
                claimed_rows = (
                    (
                        await session.execute(
                            select(Article).where(Article.id.in_(first_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
            assert all(
                article.ingest_status is IngestStatus.ANALYZING
                for article in claimed_rows
            )
            assert all(
                article.attempt_count == 1 and article.claimed_by == "worker-a"
                for article in claimed_rows
            )

            async with factory() as session:
                changed = await queue.mark(
                    session,
                    ids,
                    IngestStatus.LABELED,
                )
                await session.commit()
                counts = await queue.status_counts(session)

            assert changed == 3
            assert counts[IngestStatus.LABELED] >= 3
        finally:
            async with factory() as session:
                if ids:
                    await session.execute(delete(Article).where(Article.id.in_(ids)))
                    await session.commit()
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.integration
def test_requeue_stale_returns_or_fails_articles() -> None:
    async def run() -> None:
        engine = make_engine()
        await require_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ids: list[uuid.UUID] = []
        try:
            stale_at = datetime.now(UTC) - timedelta(hours=1)
            async with factory() as session:
                requeue = _article(
                    "requeue",
                    status=IngestStatus.ANALYZING,
                    claimed_at=stale_at,
                    attempt_count=1,
                )
                exhausted = _article(
                    "exhausted",
                    status=IngestStatus.ANALYZING,
                    claimed_at=stale_at,
                    attempt_count=3,
                )
                session.add_all([requeue, exhausted])
                await session.commit()
                ids = [requeue.id, exhausted.id]

            async with factory() as session:
                requeued, failed = await queue.requeue_stale(
                    session,
                    older_than=datetime.now(UTC) - timedelta(minutes=30),
                    limit=10,
                    max_attempts=3,
                )
                await session.commit()

            assert (requeued, failed) == (1, 1)

            async with factory() as session:
                rows = (
                    await session.execute(
                        select(Article.id, Article.ingest_status).where(
                            Article.id.in_(ids)
                        )
                    )
                ).all()
            statuses = dict(rows)
            assert statuses[ids[0]] is IngestStatus.NEW
            assert statuses[ids[1]] is IngestStatus.FAILED
        finally:
            async with factory() as session:
                if ids:
                    await session.execute(delete(Article).where(Article.id.in_(ids)))
                    await session.commit()
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.integration
def test_fail_retries_until_attempts_are_exhausted() -> None:
    async def run() -> None:
        engine = make_engine()
        await require_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ids: list[uuid.UUID] = []
        try:
            async with factory() as session:
                retry = _article("retry", attempt_count=1)
                exhausted = _article("final", attempt_count=3)
                session.add_all([retry, exhausted])
                await session.commit()
                ids = [retry.id, exhausted.id]

                retries, terminal = await queue.fail_many(
                    session,
                    [
                        ArticleFailure(
                            article_id=retry.id,
                            attempt_count=retry.attempt_count,
                            error="temporary failure.",
                        ),
                        ArticleFailure(
                            article_id=exhausted.id,
                            attempt_count=exhausted.attempt_count,
                            error="permanent failure.",
                        ),
                    ],
                    max_attempts=3,
                )
                await session.commit()

            assert (retries, terminal) == (1, 1)

            async with factory() as session:
                rows = (
                    await session.execute(
                        select(
                            Article.id, Article.ingest_status, Article.last_error
                        ).where(Article.id.in_(ids))
                    )
                ).all()
            by_id = {row[0]: row for row in rows}
            assert by_id[ids[0]][1] is IngestStatus.NEW
            assert by_id[ids[0]][2] == "temporary failure."
            assert by_id[ids[1]][1] is IngestStatus.FAILED
            assert by_id[ids[1]][2] == "permanent failure."
        finally:
            async with factory() as session:
                if ids:
                    await session.execute(delete(Article).where(Article.id.in_(ids)))
                    await session.commit()
            await engine.dispose()

    asyncio.run(run())
