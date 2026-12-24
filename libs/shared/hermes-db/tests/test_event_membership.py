"""Unit and integration tests for :mod:`hermes_db.queries.events.membership`."""

import asyncio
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
    ArticleCertainty,
    ArticleType,
    AssignmentMethod,
    CredibilityTier,
    EventScope,
    EventStatus,
    ImpactLevel,
    IngestStatus,
    RejectStage,
    VerificationStatus,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_family import ArticleFamily
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.source import Source
from hermes_db.queries.events.membership import (
    DescribeBatchItem,
    DescribeEvent,
    DescribeMember,
    EventAggregate,
    EventDescriptionUpdate,
    MemberAssignment,
    VerificationMember,
    assign_members,
    load_describe_batch,
    recompute,
    recompute_many,
    save_descriptions,
    verification_members,
)


def test_verification_members_fetches_only_verification_columns() -> None:
    event_id = uuid.uuid4()
    article_id = uuid.uuid4()
    family_id = uuid.uuid4()
    source_id = uuid.uuid4()
    row = SimpleNamespace(
        event_id=event_id,
        article_id=article_id,
        family_id=family_id,
        source_id=source_id,
        source_origin_group="wire",
        source_slug="example-wire",
        published_at=datetime(2026, 5, 1, 10, 0),
        certainty="CONFIRMED",
    )
    session = make_async_session(execute_all=[row])

    members = run(verification_members(session, [event_id]))

    assert len(members) == 1
    member = members[0]
    assert isinstance(member, VerificationMember)
    assert member.event_id == event_id
    assert member.article_id == article_id
    assert member.certainty is ArticleCertainty.CONFIRMED
    assert member.published_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)

    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "LATERAL" in sql
    for excluded in (
        "credibility",
        "article_type",
        "consequence",
        "specificity",
        "fact",
        "scale_facts",
        "entities",
        "locations",
        "sources.name",
        "articles.embedding",
    ):
        assert excluded not in sql


def test_load_describe_batch_fetches_events_and_members_in_one_query() -> None:
    event_id = uuid.uuid4()
    empty_event_id = uuid.uuid4()
    article_id = uuid.uuid4()
    family_id = uuid.uuid4()
    excluded_id = uuid.uuid4()
    rows = [
        SimpleNamespace(
            id=event_id,
            category="CONFLICT",
            ai_headline="Headline",
            ai_summary="Summary",
            impact_level=ImpactLevel.MAJOR,
            scope=EventScope.CITY,
            has_location=True,
            location_name="Geneva",
            country_code="CH",
            locations=[{"name": "Geneva", "country_code": "CH"}],
            actors=[],
            article_id=article_id,
            family_id=family_id,
            source_name="Example Wire",
            published_at=datetime(2026, 5, 1, 10, 0),
            fact="Talks opened.",
            scale_facts={"count": 3},
            entities=[{"name": "Geneva"}],
            member_locations=[{"name": "Geneva", "country_code": "CH"}],
        ),
        SimpleNamespace(
            id=empty_event_id,
            category="DISASTER",
            ai_headline="Empty event",
            ai_summary=None,
            impact_level=ImpactLevel.MINOR,
            scope=EventScope.LOCAL,
            has_location=False,
            location_name=None,
            country_code=None,
            locations=[],
            actors=[],
            article_id=None,
            family_id=None,
            source_name=None,
            published_at=None,
            fact=None,
            scale_facts=None,
            entities=None,
            member_locations=None,
        ),
    ]
    session = make_async_session(execute_all=rows)

    batch = run(
        load_describe_batch(
            session,
            statuses=(EventStatus.ACTIVE, EventStatus.STALE),
            unhashed_only=True,
            exclude={excluded_id},
            limit=25,
        )
    )

    session.execute.assert_awaited_once()
    assert len(batch) == 2
    assert isinstance(batch[0], DescribeBatchItem)
    assert isinstance(batch[0].event, DescribeEvent)
    assert batch[0].event.has_location is True
    assert len(batch[0].members) == 1
    member = batch[0].members[0]
    assert isinstance(member, DescribeMember)
    assert member.event_id == event_id
    assert member.article_id == article_id
    assert member.source_name == "Example Wire"
    assert member.published_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert member.scale_facts == (("count", 3),)
    assert member.entities == ({"name": "Geneva"},)
    assert member.locations == ({"name": "Geneva", "country_code": "CH"},)
    assert batch[1].event.id == empty_event_id
    assert batch[1].members == ()

    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "WITH pending_describe_events AS" in sql
    assert "LATERAL" in sql
    assert "LIMIT" in sql
    assert "pending_describe_events.importance_score DESC" in sql
    for excluded in (
        "events.embedding",
        "score_breakdown",
        "credibility",
        "article_type",
        "consequence",
        "specificity",
        "certainty",
        "origin_group",
        "slug",
        "articles.embedding",
        "input_quality",
    ):
        assert excluded not in sql

    empty_session = make_async_session()
    assert run(load_describe_batch(empty_session, statuses=())) == []
    empty_session.execute.assert_not_awaited()


def test_save_descriptions_updates_point_clears_location_and_bumps_version() -> None:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()
    session = make_async_session()

    run(
        save_descriptions(
            session,
            [
                EventDescriptionUpdate(
                    event_id=first_id,
                    ai_headline="Updated",
                    ai_summary="Updated summary.",
                    impact_level=ImpactLevel.MAJOR,
                    scope=EventScope.CITY,
                    locations=[{"name": "Kyiv", "country_code": "UA"}],
                    location_name="Kyiv",
                    country_code="UA",
                    actors=[],
                    member_hash="h1",
                    location="SRID=4326;POINT(30.52 50.45)",
                    bump_version=True,
                ),
                EventDescriptionUpdate(
                    event_id=second_id,
                    ai_headline="Unchanged",
                    ai_summary=None,
                    impact_level=ImpactLevel.MODERATE,
                    scope=EventScope.COUNTRY,
                    locations=[],
                    location_name=None,
                    country_code=None,
                    actors=[],
                    member_hash="h2",
                    clear_location=True,
                    bump_version=False,
                ),
            ],
            now=now,
        )
    )

    assert session.execute.await_count == 2
    first_sql = str(
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    assert "ST_GeomFromEWKT" in first_sql
    assert "events.version + " in first_sql
    second_compiled = session.execute.call_args_list[1].args[0].compile(
        dialect=postgresql.dialect()
    )
    second_sql = str(second_compiled)
    assert "location=" in second_sql
    assert second_compiled.params["location"] is None
    assert "events.version" not in second_sql


def test_recompute_averages_embeddings_in_sql() -> None:
    event_id = uuid.uuid4()
    family_id = uuid.uuid4()
    member_row = SimpleNamespace(
        event_id=event_id,
        article_id=uuid.uuid4(),
        family_id=family_id,
        source_id=uuid.uuid4(),
        source_origin_group="wire",
        source_slug="example-wire",
        published_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        certainty=ArticleCertainty.CONFIRMED,
    )
    members_res = MagicMock()
    members_res.all.return_value = [member_row]
    family_res = MagicMock()
    family_res.all.return_value = [
        SimpleNamespace(id=family_id, primary_origin_group="wire")
    ]
    update_res = MagicMock()

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[members_res, family_res, update_res])

    aggregate = run(recompute(session, event_id))

    assert isinstance(aggregate, EventAggregate)
    assert aggregate.article_count == 1
    assert aggregate.family_count == 1
    assert aggregate.verification_status is VerificationStatus.SINGLE_SOURCE

    update_sql = str(
        session.execute.call_args_list[2].args[0].compile(dialect=postgresql.dialect())
    )
    assert "avg(articles.embedding)" in update_sql
    assert "UPDATE events" in update_sql
    assert "member_hash" not in update_sql


def test_recompute_many_finalize_clears_member_hash_and_reactivates_stale() -> None:
    event_id = uuid.uuid4()
    family_id = uuid.uuid4()
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member_row = SimpleNamespace(
        event_id=event_id,
        article_id=uuid.uuid4(),
        family_id=family_id,
        source_id=uuid.uuid4(),
        source_origin_group="wire",
        source_slug="example-wire",
        published_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        certainty=ArticleCertainty.CONFIRMED,
    )
    members_res = MagicMock()
    members_res.all.return_value = [member_row]
    family_res = MagicMock()
    family_res.all.return_value = [
        SimpleNamespace(id=family_id, primary_origin_group="wire")
    ]
    update_res = MagicMock()

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[members_res, family_res, update_res])

    aggregates = run(recompute_many(session, [event_id], finalize=True, now=now))

    assert aggregates[event_id].first_published_at == member_row.published_at
    update_sql = str(
        session.execute.call_args_list[2].args[0].compile(dialect=postgresql.dialect())
    )
    assert "UPDATE events" in update_sql
    assert "member_hash" in update_sql
    assert "first_reported_at" in update_sql
    assert "last_updated_at" in update_sql
    assert "events.status" in update_sql


def test_recompute_many_handles_empty_event_ids() -> None:
    session = make_async_session()

    assert run(recompute_many(session, [])) == {}
    session.execute.assert_not_awaited()


def test_assign_members_inserts_members_and_updates_articles() -> None:
    session = make_async_session()
    event_id = uuid.uuid4()
    article_id = uuid.uuid4()
    assigned_at = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    run(
        assign_members(
            session,
            [
                MemberAssignment(
                    event_id=event_id,
                    article_id=article_id,
                    method=AssignmentMethod.AUTO,
                    confidence=0.9,
                    score_breakdown={"band": "auto"},
                    assigned_at=assigned_at,
                )
            ],
        )
    )

    session.add.assert_not_called()
    assert session.execute.await_count == 2
    insert_sql = str(
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    update_sql = str(
        session.execute.call_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    assert "INSERT INTO event_members" in insert_sql
    assert "score_breakdown" in insert_sql
    assert "UPDATE articles" in update_sql
    assert "ingest_status" in update_sql
    assert "claimed_at" in update_sql
    assert "claimed_by" in update_sql
    assert "reject_stage" in update_sql
    assert "reject_reason" in update_sql
    assert "rejected_at" in update_sql

    empty_session = make_async_session()
    run(assign_members(empty_session, []))
    empty_session.execute.assert_not_awaited()


@pytest.mark.integration
def test_recompute_many_and_recompute_match_in_database() -> None:
    async def run_integration() -> None:
        engine = make_engine()
        article_ids: list[uuid.UUID] = []
        event_ids: list[uuid.UUID] = []
        family_ids: list[uuid.UUID] = []
        source_ids: list[uuid.UUID] = []
        try:
            await require_schema(engine)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            published = [
                datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
                datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
                datetime(2026, 11, 20, 11, 0, tzinfo=UTC),
            ]
            async with factory() as session:
                source_a = Source(
                    name="Wire A",
                    slug=f"wire-a-{uuid.uuid4().hex[:8]}",
                    url="https://wire-a.example.com",
                    origin_group="wire-a",
                    credibility=CredibilityTier.TIER_1,
                )
                source_b = Source(
                    name="Wire B",
                    slug=f"wire-b-{uuid.uuid4().hex[:8]}",
                    url="https://wire-b.example.com",
                    origin_group="wire-b",
                    credibility=CredibilityTier.TIER_1,
                )
                family_a = ArticleFamily(
                    title_simhash="0" * 16,
                    primary_origin_group="wire-a",
                )
                family_b = ArticleFamily(
                    title_simhash="1" * 16,
                    primary_origin_group="wire-b",
                )
                event_one = Event(
                    ai_headline="Event one",
                    category="CONFLICT",
                    category_color="#EF4444",
                    scope=EventScope.CITY,
                    impact_level=ImpactLevel.MAJOR,
                )
                event_two = Event(
                    ai_headline="Event two",
                    category="CONFLICT",
                    category_color="#EF4444",
                    scope=EventScope.CITY,
                    impact_level=ImpactLevel.MINOR,
                )
                session.add_all(
                    [source_a, source_b, family_a, family_b, event_one, event_two]
                )
                await session.flush()

                articles = [
                    Article(
                        title="Article one",
                        url=f"https://example.com/{uuid.uuid4().hex}",
                        published_at=published[0],
                        ingest_status=IngestStatus.CLUSTERED,
                        event_id=event_one.id,
                        source_id=source_a.id,
                        family_id=family_a.id,
                    ),
                    Article(
                        title="Article two",
                        url=f"https://example.com/{uuid.uuid4().hex}",
                        published_at=published[1],
                        ingest_status=IngestStatus.CLUSTERED,
                        event_id=event_one.id,
                        source_id=source_b.id,
                        family_id=family_b.id,
                    ),
                    Article(
                        title="Article three",
                        url=f"https://example.com/{uuid.uuid4().hex}",
                        published_at=published[2],
                        ingest_status=IngestStatus.CLUSTERED,
                        event_id=event_two.id,
                        source_id=source_a.id,
                        family_id=family_a.id,
                    ),
                ]
                session.add_all(articles)
                await session.flush()
                labels = [
                    ArticleLabel(
                        article_id=article.id,
                        prompt_version="label-v1",
                        model="test-model",
                        is_event=True,
                        fact=f"Fact for {article.title}",
                        certainty=(
                            ArticleCertainty.CONFIRMED
                            if index < 2
                            else ArticleCertainty.REPORTED
                        ),
                        consequence=4,
                        specificity=4,
                        article_type=ArticleType.BREAKING,
                    )
                    for index, article in enumerate(articles)
                ]
                members = [
                    EventMember(
                        event_id=article.event_id,
                        article_id=article.id,
                        assigned_at=published[index],
                        method=AssignmentMethod.AUTO,
                        confidence=0.9,
                        score_breakdown={"band": "auto"},
                        is_current=True,
                    )
                    for index, article in enumerate(articles)
                ]
                session.add_all([*labels, *members])
                await session.commit()

                article_ids.extend(article.id for article in articles)
                event_ids.extend([event_one.id, event_two.id])
                family_ids.extend([family_a.id, family_b.id])
                source_ids.extend([source_a.id, source_b.id])

            async with factory() as session:
                aggregates = await recompute_many(session, [event_ids[0], event_ids[1]])
                assert aggregates[event_ids[0]] == await recompute(
                    session, event_ids[0]
                )
                assert aggregates[event_ids[1]] == await recompute(
                    session, event_ids[1]
                )
                assert aggregates[event_ids[0]].article_count == 2
                assert aggregates[event_ids[0]].source_count == 2
                assert aggregates[event_ids[0]].family_count == 2
                assert aggregates[event_ids[0]].latest_published_at == published[1]
                assert aggregates[event_ids[0]].first_published_at == published[0]
                assert aggregates[event_ids[1]].article_count == 1
                assert (
                    aggregates[event_ids[1]].verification_status
                    is VerificationStatus.SINGLE_SOURCE
                )
                await session.commit()
        finally:
            await cleanup_cluster_rows(
                engine,
                article_ids=article_ids,
                event_ids=event_ids,
                family_ids=family_ids,
                source_ids=source_ids,
            )
            await engine.dispose()

    asyncio.run(run_integration())


@pytest.mark.integration
def test_assign_members_persists_membership_and_clears_claims() -> None:
    async def run_integration() -> None:
        engine = make_engine()
        article_ids: list[uuid.UUID] = []
        event_ids: list[uuid.UUID] = []
        try:
            await require_schema(engine)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            claimed_at = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
            assigned_at = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
            async with factory() as session:
                event = Event(
                    ai_headline="Event",
                    category="CONFLICT",
                    category_color="#EF4444",
                )
                session.add(event)
                await session.flush()
                articles = [
                    Article(
                        title="Claimed article",
                        url=f"https://example.com/{uuid.uuid4().hex}",
                        published_at=claimed_at,
                        ingest_status=IngestStatus.LABELED,
                        claimed_at=claimed_at,
                        claimed_by="worker-a",
                        last_error="boom",
                        reject_stage=RejectStage.GATE,
                        reject_reason="rejected",
                        rejected_at=claimed_at,
                    ),
                    Article(
                        title="Second article",
                        url=f"https://example.com/{uuid.uuid4().hex}",
                        published_at=claimed_at,
                        ingest_status=IngestStatus.LABELED,
                        claimed_at=claimed_at,
                        claimed_by="worker-b",
                        last_error="stale",
                        reject_stage=RejectStage.LABEL,
                        reject_reason="no event",
                        rejected_at=claimed_at,
                    ),
                ]
                session.add_all(articles)
                await session.flush()
                article_ids.extend(article.id for article in articles)
                event_ids.append(event.id)
                await assign_members(
                    session,
                    [
                        MemberAssignment(
                            event_id=event.id,
                            article_id=articles[0].id,
                            method=AssignmentMethod.LLM,
                            confidence=0.73,
                            score_breakdown={"band": "llm", "embedding": 0.8},
                            assigned_at=assigned_at,
                        ),
                        MemberAssignment(
                            event_id=event.id,
                            article_id=articles[1].id,
                            method=AssignmentMethod.AUTO,
                            confidence=0.91,
                            score_breakdown={"band": "auto", "embedding": 0.95},
                            assigned_at=assigned_at,
                        ),
                    ],
                )
                await session.commit()

            async with factory() as session:
                members = (
                    (
                        await session.execute(
                            select(EventMember)
                            .where(EventMember.event_id == event_ids[0])
                            .where(EventMember.is_current.is_(True))
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(members) == 2
                by_article = {member.article_id: member for member in members}
                first = by_article[article_ids[0]]
                assert first.method is AssignmentMethod.LLM
                assert first.confidence == pytest.approx(0.73)
                assert first.score_breakdown == {
                    "band": "llm",
                    "embedding": 0.8,
                }
                assert first.assigned_at == assigned_at
                assert first.removed_at is None
                second = by_article[article_ids[1]]
                assert second.method is AssignmentMethod.AUTO
                assert second.confidence == pytest.approx(0.91)

                rows = (
                    (
                        await session.execute(
                            select(Article).where(Article.id.in_(article_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) == 2
                for article in rows:
                    assert article.event_id == event_ids[0]
                    assert article.assigned_at == assigned_at
                    assert article.ingest_status is IngestStatus.CLUSTERED
                    assert article.claimed_at is None
                    assert article.claimed_by is None
                    assert article.last_error is None
                    assert article.reject_stage is None
                    assert article.reject_reason is None
                    assert article.rejected_at is None
                methods = {article.assignment_method for article in rows}
                assert methods == {AssignmentMethod.LLM, AssignmentMethod.AUTO}
        finally:
            await cleanup_cluster_rows(
                engine,
                article_ids=article_ids,
                event_ids=event_ids,
            )
            await engine.dispose()

    asyncio.run(run_integration())
