"""Unit and integration tests for :mod:`hermes_db.queries.events.assignment`."""

import asyncio
import math
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import make_async_session, run
from integration_utils import cleanup_cluster_rows, make_engine, require_schema
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker

from hermes_db.enums import (
    ArticleCategory,
    EventForm,
    EventScope,
    EventStatus,
    ImpactLevel,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.events.event import Event
from hermes_db.queries.events.assignment import (
    AssignableArticle,
    EventCandidate,
    EventSeed,
    create_events,
    get_batch_similarities,
    get_event_candidates_by_ids,
    load_clustering_batch,
)


def test_load_clustering_batch_maps_full_and_nullable_article_fields() -> None:
    full_id = uuid.uuid4()
    minimal_id = uuid.uuid4()
    published_at = datetime(2026, 5, 1, 10, 0)
    event_time = datetime(2026, 5, 1, 8, 30, tzinfo=UTC)
    since = datetime(2026, 4, 24, 0, 0)
    rows = [
        SimpleNamespace(
            id=full_id,
            title="Summit opens in Geneva",
            published_at=published_at,
            has_embedding=True,
            fact="Leaders opened talks in Geneva.",
            event_time=event_time,
            category="POLITICS",
            event_form="POLICY_ACTION",
            severity=3,
            scope="GLOBAL",
            entities=[{"name": "Geneva", "kind": "LOCATION"}],
            locations=[{"name": "Geneva", "country_code": "CH"}],
            candidate_pairs=[],
        ),
        SimpleNamespace(
            id=minimal_id,
            title="Update",
            published_at=None,
            has_embedding=False,
            fact="An update occurred.",
            event_time=None,
            category=None,
            event_form=None,
            severity=None,
            scope=None,
            entities=None,
            locations=None,
            candidate_pairs=[],
        ),
    ]
    session = make_async_session(execute_all=rows)

    articles, candidates = run(load_clustering_batch(session, since=since, limit=25))

    assert session.execute.call_count == 1
    assert len(articles) == 2
    full = articles[0]
    assert isinstance(full, AssignableArticle)
    assert full.id == full_id
    assert full.title == "Summit opens in Geneva"
    assert full.published_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert full.event_time == event_time
    assert full.has_embedding is True
    assert full.category is ArticleCategory.POLITICS
    assert full.event_form is EventForm.POLICY_ACTION
    assert full.severity == 3
    assert full.scope is EventScope.GLOBAL
    assert full.entities == ({"name": "Geneva", "kind": "LOCATION"},)
    assert full.locations == ({"name": "Geneva", "country_code": "CH"},)

    minimal = articles[1]
    assert minimal.id == minimal_id
    assert minimal.title == "Update"
    assert minimal.published_at is None
    assert minimal.event_time is None
    assert minimal.has_embedding is False
    assert minimal.category is ArticleCategory.OTHER
    assert minimal.event_form is None
    assert minimal.severity is None
    assert minimal.scope is None
    assert minimal.entities == ()
    assert minimal.locations == ()
    assert candidates == {full_id: [], minimal_id: []}

    compiled = str(
        session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    )
    assert "WITH unclustered_articles AS" in compiled
    assert "LATERAL" in compiled
    assert "sources" not in compiled
    assert "articles.embedding," not in compiled
    assert "articles.title" not in compiled.split("SELECT", 2)[1]
    assert "feed_summary" not in compiled
    assert "coalesce(" in compiled
    assert "LIMIT" in compiled


def test_load_clustering_batch_handles_empty_result_in_single_query() -> None:
    empty_session = make_async_session(execute_all=[])
    assert run(load_clustering_batch(empty_session, limit=10)) == ([], {})
    assert empty_session.execute.call_count == 1


def test_load_clustering_batch_hydrates_shared_events_and_signals_in_two_round_trips() -> None:
    article_a = uuid.uuid4()
    article_b = uuid.uuid4()
    event_with_members = uuid.uuid4()
    event_without_members = uuid.uuid4()

    article_rows = [
        SimpleNamespace(
            id=article_a,
            title="Summit opens",
            published_at=None,
            has_embedding=True,
            fact="Leaders opened talks.",
            event_time=None,
            category="POLITICS",
            event_form="POLICY_ACTION",
            severity=3,
            scope="GLOBAL",
            entities=[],
            locations=[{"name": "Geneva", "country_code": "CH"}],
            candidate_pairs=[
                [str(event_with_members), 0.92],
                [str(event_without_members), 0.55],
            ],
        ),
        SimpleNamespace(
            id=article_b,
            title="Talks continue",
            published_at=None,
            has_embedding=False,
            fact="Delegations met again.",
            event_time=None,
            category="POLITICS",
            event_form="POLICY_ACTION",
            severity=3,
            scope="GLOBAL",
            entities=[],
            locations=[],
            candidate_pairs=[[str(event_with_members), 0.0]],
        ),
    ]
    event_rows = [
        SimpleNamespace(
            id=event_with_members,
            ai_headline="Geneva talks begin",
            ai_summary="Talks began.",
            category="POLITICS",
            scope="GLOBAL",
            event_time=datetime(2026, 5, 1, 9, 0),
            latest_published_at=None,
            country_code="CH",
            latitude=46.2,
            longitude=6.14,
            member_hash="abc",
            locations=None,
            member_entities=[
                [{"name": " Geneva "}, {"name": ""}],
                [{"name": "geneva"}, {"name": "UN"}],
                None,
            ],
            member_forms=["POLICY_ACTION", "STATEMENT", "POLICY_ACTION"],
        ),
        SimpleNamespace(
            id=event_without_members,
            ai_headline="Geneva briefing",
            ai_summary=None,
            category="POLITICS",
            scope=EventScope.CITY,
            event_time=None,
            latest_published_at=None,
            country_code=None,
            latitude=None,
            longitude=None,
            member_hash=None,
            locations=[],
            member_entities=[],
            member_forms=[],
        ),
    ]
    first_result = MagicMock()
    first_result.all.return_value = article_rows
    second_result = MagicMock()
    second_result.all.return_value = event_rows
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[first_result, second_result])

    articles, candidates = run(
        load_clustering_batch(
            session,
            limit=25,
            since=datetime(2026, 4, 24, 0, 0, tzinfo=UTC),
        )
    )

    assert session.execute.call_count == 2
    assert [article.id for article in articles] == [article_a, article_b]
    assert len(candidates[article_a]) == 2
    assert len(candidates[article_b]) == 1
    cand_a0, cand_a1 = candidates[article_a]
    cand_b0 = candidates[article_b][0]
    assert isinstance(cand_a0, EventCandidate)
    assert cand_a0.id == event_with_members
    assert cand_a0.embedding_similarity == 0.92
    assert cand_a0.entities == frozenset({"geneva", "un"})
    assert cand_a0.event_form is EventForm.POLICY_ACTION
    assert cand_a0.locations == ()
    assert cand_a0.event_time == datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    assert cand_a1.id == event_without_members
    assert cand_a1.embedding_similarity == 0.55
    assert cand_a1.entities == frozenset()
    assert cand_a1.event_form is None
    assert cand_b0.id == event_with_members
    assert cand_b0.embedding_similarity == 0.0

    first_sql = str(
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    second_sql = str(
        session.execute.call_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    assert "WITH unclustered_articles AS" in first_sql
    assert "FROM events, articles" not in first_sql
    assert "events.embedding_model =" in first_sql
    assert "WITH ORDINALITY AS loc(value, ord)" in first_sql
    assert "events.country_code =" in first_sql
    assert "jsonb_agg(" in first_sql
    assert "feed_summary" not in first_sql
    lateral_sql = first_sql.split("cand_agg.candidate_pairs", 1)[1].split(
        "AS ranked_candidates", 1
    )[0]
    assert "ORDER BY embedding_similarity DESC, last_updated_at DESC" in lateral_sql
    assert lateral_sql.rfind("ORDER BY") < lateral_sql.rfind("LIMIT")
    assert "member_signals" in second_sql
    assert "events.embedding," not in second_sql


def test_get_event_candidates_by_ids_scores_subset_in_sql() -> None:
    empty_session = make_async_session()
    article = AssignableArticle(
        id=uuid.uuid4(),
        title="Summit opens",
        fact="Leaders opened talks.",
        has_embedding=True,
        locations=(),
    )
    assert run(get_event_candidates_by_ids(empty_session, article, [])) == []
    empty_session.execute.assert_not_called()

    event_id = uuid.uuid4()
    row = SimpleNamespace(
        id=event_id,
        ai_headline="Geneva talks begin",
        ai_summary="Talks began.",
        category="POLITICS",
        scope="GLOBAL",
        event_time=datetime(2026, 5, 1, 9, 0),
        latest_published_at=None,
        country_code="CH",
        latitude=46.2,
        longitude=6.14,
        member_hash=None,
        embedding_similarity=0.91,
        locations=None,
        member_entities=[[{"name": "Geneva"}]],
        member_forms=["POLICY_ACTION"],
    )
    event_result = MagicMock()
    event_result.all.return_value = [row]
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[event_result])

    result = run(get_event_candidates_by_ids(session, article, [event_id, event_id]))

    assert session.execute.call_count == 1
    assert len(result) == 1
    assert result[0].id == event_id
    assert result[0].embedding_similarity == 0.91
    assert result[0].entities == frozenset({"geneva"})
    sql = str(
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    assert "events.id IN" in sql
    assert "AS embedding_similarity" in sql


def _seed(index: int) -> EventSeed:
    moment = datetime(2026, 11, 20, 12, index, tzinfo=UTC)
    return EventSeed(
        headline=f"Headline {index}",
        summary=f"Summary {index}",
        category="CONFLICT" if index == 0 else "POLITICS",
        category_color="#EF4444" if index == 0 else "#3B82F6",
        impact_level=ImpactLevel.MAJOR if index == 0 else ImpactLevel.MODERATE,
        scope=EventScope.CITY if index == 0 else EventScope.COUNTRY,
        event_time=moment,
        first_reported_at=moment,
        latest_published_at=moment,
        now=moment,
        location_name="Kyiv" if index == 0 else None,
        country_code="UA" if index == 0 else None,
        locations=(
            (
                {"name": "Kyiv", "country_code": "UA"},
                {"name": "Lviv", "country_code": "UA"},
            )
            if index == 0
            else ()
        ),
    )


def test_create_events_inserts_multiple_rows_in_one_statement() -> None:
    session = make_async_session()

    event_ids = run(create_events(session, [_seed(0), _seed(1)]))

    assert len(event_ids) == 2
    assert len(set(event_ids)) == 2
    session.execute.assert_awaited_once()
    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "INSERT INTO events" in sql
    assert "member_hash" in sql
    assert "locations" in sql

    empty_session = make_async_session()
    assert run(create_events(empty_session, [])) == []
    empty_session.execute.assert_not_awaited()


def test_get_batch_similarities_maps_rows_and_skips_small_batches() -> None:
    left_id, right_id = uuid.uuid4(), uuid.uuid4()
    session = make_async_session(execute_all=[(left_id, right_id, 0.82)])

    result = run(get_batch_similarities(session, [left_id, right_id, right_id]))

    assert result == {frozenset({left_id, right_id}): 0.82}
    assert result[frozenset({right_id, left_id})] == 0.82
    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "FROM articles" in sql
    assert "embedding_model" in sql
    assert "articles_1" in sql
    assert "articles_2" in sql

    empty_session = make_async_session()
    assert run(get_batch_similarities(empty_session, [])) == {}
    assert run(get_batch_similarities(empty_session, [left_id])) == {}
    empty_session.execute.assert_not_awaited()


@pytest.mark.integration
def test_create_events_persists_seed_fields_in_database() -> None:
    async def run_integration() -> None:
        engine = make_engine()
        event_ids: list[uuid.UUID] = []
        try:
            await require_schema(engine)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            seeds = [_seed(0), _seed(1)]
            async with factory() as session:
                event_ids = await create_events(session, seeds)
                await session.commit()

            async with factory() as session:
                rows = (
                    (
                        await session.execute(
                            select(Event).where(Event.id.in_(event_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(rows) == 2
            by_id = {row.id: row for row in rows}
            first = by_id[event_ids[0]]
            assert first.ai_headline == "Headline 0"
            assert first.ai_summary == "Summary 0"
            assert first.category == "CONFLICT"
            assert first.category_color == "#EF4444"
            assert first.impact_level is ImpactLevel.MAJOR
            assert first.scope is EventScope.CITY
            assert first.event_time == seeds[0].event_time
            assert first.first_reported_at == seeds[0].first_reported_at
            assert first.latest_published_at == seeds[0].latest_published_at
            assert first.first_seen_at == seeds[0].now
            assert first.last_updated_at == seeds[0].now
            assert first.last_member_added_at == seeds[0].now
            assert first.location_name == "Kyiv"
            assert first.country_code == "UA"
            assert first.locations == [
                {"name": "Kyiv", "country_code": "UA"},
                {"name": "Lviv", "country_code": "UA"},
            ]
            assert first.location is None
            assert first.member_hash is None
            assert first.status is EventStatus.ACTIVE
            assert first.article_count == 0
            assert first.source_count == 0
            assert first.family_count == 0
            assert first.independent_origin_count == 0
            assert first.embedding_model is None

            second = by_id[event_ids[1]]
            assert second.ai_headline == "Headline 1"
            assert second.ai_summary == "Summary 1"
            assert second.category == "POLITICS"
            assert second.category_color == "#3B82F6"
            assert second.impact_level is ImpactLevel.MODERATE
            assert second.scope is EventScope.COUNTRY
            assert second.locations == []
            assert second.location_name is None
            assert second.country_code is None
            assert second.location is None
        finally:
            await cleanup_cluster_rows(engine, event_ids=event_ids)
            await engine.dispose()

    asyncio.run(run_integration())


def _vector(x: float, y: float) -> list[float]:
    return [x, y, *([0.0] * 2046)]


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    return dot / (left_norm * right_norm)


@pytest.mark.integration
def test_get_batch_similarities_matches_direct_cosine_in_database() -> None:
    async def run_integration() -> None:
        engine = make_engine()
        article_ids: list[uuid.UUID] = []
        try:
            await require_schema(engine)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            first_vector = _vector(0.6, 0.8)
            second_vector = _vector(1.0, 0.0)
            async with factory() as session:
                same_model_a = Article(
                    title="Same model A",
                    url=f"https://example.com/{uuid.uuid4().hex}",
                    embedding=first_vector,
                    embedding_model="model-a",
                    embedding_input_hash="hash-a",
                )
                same_model_b = Article(
                    title="Same model B",
                    url=f"https://example.com/{uuid.uuid4().hex}",
                    embedding=second_vector,
                    embedding_model="model-a",
                    embedding_input_hash="hash-b",
                )
                other_model = Article(
                    title="Other model",
                    url=f"https://example.com/{uuid.uuid4().hex}",
                    embedding=second_vector,
                    embedding_model="model-b",
                    embedding_input_hash="hash-c",
                )
                missing_embedding = Article(
                    title="Missing embedding",
                    url=f"https://example.com/{uuid.uuid4().hex}",
                )
                session.add_all(
                    [same_model_a, same_model_b, other_model, missing_embedding]
                )
                await session.commit()
                article_ids.extend(
                    [
                        same_model_a.id,
                        same_model_b.id,
                        other_model.id,
                        missing_embedding.id,
                    ]
                )

            async with factory() as session:
                forward = await get_batch_similarities(session, article_ids)
                backward = await get_batch_similarities(
                    session, list(reversed(article_ids))
                )

            expected_key = frozenset({article_ids[0], article_ids[1]})
            assert forward == backward
            assert set(forward) == {expected_key}
            expected = _cosine(first_vector, second_vector)
            assert forward[expected_key] == pytest.approx(expected, abs=1e-2)
        finally:
            await cleanup_cluster_rows(engine, article_ids=article_ids)
            await engine.dispose()

    asyncio.run(run_integration())
