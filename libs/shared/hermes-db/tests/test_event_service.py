"""Read-side tests for :mod:`hermes_db.queries.events.read`."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from conftest import make_async_session, make_uuid, run
from sqlalchemy.dialects import postgresql

from hermes_db.enums import EventScope, EventStatus, ImpactLevel
from hermes_db.models.events.event import Event
from hermes_db.queries.events import read
from hermes_db.queries.events.membership import LabeledMember
from hermes_db.queries.events.read import EventOrder, EventSnapshot, EventWithMembers


def _result(
    *,
    scalars: list[object] | None = None,
    rows: list[object] | None = None,
    scalar_one_or_none: object | None = None,
):
    result = MagicMock()
    scalars_mock = MagicMock()
    scalars_mock.all = MagicMock(return_value=scalars or [])
    result.scalars = MagicMock(return_value=scalars_mock)
    result.all = MagicMock(return_value=rows or [])
    result.scalar_one_or_none = MagicMock(return_value=scalar_one_or_none)
    return result


def test_get_events_returns_scalars() -> None:
    event = MagicMock(spec=Event)
    session = make_async_session(execute_scalars=[event])

    events = run(read.get_events(session, status=EventStatus.ACTIVE, limit=10))

    assert events == [event]
    session.execute.assert_awaited_once()
    session.commit.assert_not_awaited()


def test_get_events_accepts_scope_and_no_status() -> None:
    session = make_async_session(execute_scalars=[])

    assert run(read.get_events(session, status=None, scope=EventScope.CITY)) == []


def test_get_events_by_bbox_returns_rows() -> None:
    event = MagicMock(spec=Event)
    row = (event, -0.1, 51.5, "London")
    session = make_async_session(execute_all=[row])

    rows = run(
        read.get_events_by_bbox(
            session,
            north=52.0,
            south=51.0,
            east=1.0,
            west=-1.0,
        )
    )

    assert rows == [row]
    session.commit.assert_not_awaited()


def test_get_event_by_id_returns_survivor_after_merge_redirect() -> None:
    survivor_id = make_uuid()
    loser = MagicMock(spec=Event)
    loser.merged_into_id = survivor_id
    survivor = MagicMock(spec=Event)
    survivor.merged_into_id = None

    session = make_async_session()
    session.execute = AsyncMock(
        side_effect=[
            _result(scalar_one_or_none=loser),
            _result(scalar_one_or_none=survivor),
        ]
    )

    result = run(read.get_event_by_id(session, make_uuid()))

    assert result is survivor
    assert session.execute.await_count == 2


def test_get_event_by_id_returns_none_when_missing() -> None:
    session = make_async_session()
    session.execute = AsyncMock(return_value=_result(scalar_one_or_none=None))

    assert run(read.get_event_by_id(session, make_uuid())) is None


def test_get_event_by_id_breaks_merge_cycles() -> None:
    first_id = make_uuid()
    second_id = make_uuid()
    first = MagicMock(spec=Event)
    first.merged_into_id = second_id
    second = MagicMock(spec=Event)
    second.merged_into_id = first_id

    session = make_async_session()
    session.execute = AsyncMock(
        side_effect=[
            _result(scalar_one_or_none=first),
            _result(scalar_one_or_none=second),
        ]
    )

    assert run(read.get_event_by_id(session, first_id)) is None
    assert session.execute.await_count == 2


def test_get_active_events_maps_rows_to_dicts() -> None:
    event_id = uuid.uuid4()
    session = make_async_session(
        execute_all=[(event_id, "Headline", "Berlin", "POLITICS")]
    )

    result = run(read.get_active_events(session))

    assert result == [
        {
            "id": str(event_id),
            "headline": "Headline",
            "location_name": "Berlin",
            "category": "POLITICS",
        }
    ]


def test_get_active_events_normalizes_missing_location() -> None:
    session = make_async_session(
        execute_all=[(make_uuid(), "Headline", None, "POLITICS")]
    )

    assert run(read.get_active_events(session))[0]["location_name"] == "N/A"


def test_get_active_events_by_embeddings_deduplicates_and_skips_empty() -> None:
    event_id = uuid.uuid4()
    session = make_async_session(
        execute_all=[(event_id, "Headline", "City", "POLITICS")]
    )

    result = run(
        read.get_active_events_by_embeddings(
            session,
            [None, [], [0.1] * 8, [0.2] * 8],
        )
    )

    assert result == [
        {
            "id": str(event_id),
            "headline": "Headline",
            "location_name": "City",
            "category": "POLITICS",
        }
    ]
    assert session.execute.await_count == 2


def test_get_active_events_by_embeddings_empty_input_skips_query() -> None:
    session = make_async_session()

    assert run(read.get_active_events_by_embeddings(session, [])) == []
    session.execute.assert_not_awaited()


def test_event_timestamp_defaults_are_utc() -> None:
    event = MagicMock(spec=Event)
    event.first_reported_at = datetime.now(UTC)
    assert event.first_reported_at.tzinfo is UTC


def test_relationship_counts_delegates_to_relationships_queries() -> None:
    first = make_uuid()
    second = make_uuid()
    session = make_async_session(execute_all=[(first, second)])

    counts = run(read.relationship_counts(session, [first, second]))

    assert counts == {first: 1, second: 1}
    session.execute.assert_awaited_once()


def test_get_event_ids_supports_all_status_filter_modes() -> None:
    first = make_uuid()
    second = make_uuid()

    for statuses in (
        None,
        (EventStatus.ACTIVE,),
        (EventStatus.STALE,),
        (EventStatus.ACTIVE, EventStatus.STALE),
    ):
        session = make_async_session(execute_scalars=[first])
        result = run(
            read.get_event_ids(
                session,
                statuses=statuses,
                unhashed_only=True,
                exclude={second},
                limit=25,
            )
        )
        assert result == [first]
        stmt = session.execute.call_args.args[0]
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "events.merged_into_id IS NULL" in sql
        assert "events.member_hash IS NULL" in sql
        assert "events.id NOT IN" in sql
        assert "LIMIT" in sql
        if statuses is None:
            assert "events.status IN" not in sql
        else:
            assert "events.status IN" in sql
            assert tuple(compiled.params["status_1"]) == statuses

    empty_session = make_async_session()
    assert run(read.get_event_ids(empty_session, statuses=())) == []
    empty_session.execute.assert_not_awaited()


def test_count_events_applies_filters_and_empty_statuses() -> None:
    session = make_async_session()
    session.scalar = AsyncMock(return_value=7)

    total = run(
        read.count_events(
            session,
            statuses=(EventStatus.ACTIVE, EventStatus.STALE),
            unhashed_only=True,
        )
    )

    assert total == 7
    sql = str(session.scalar.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "count(*)" in sql.lower()
    assert "events.status IN" in sql
    assert "events.merged_into_id IS NULL" in sql
    assert "events.member_hash IS NULL" in sql

    empty_session = make_async_session()
    empty_session.scalar = AsyncMock()
    assert run(read.count_events(empty_session, statuses=())) == 0
    empty_session.scalar.assert_not_awaited()


def test_get_event_ids_supports_importance_order() -> None:
    event_id = make_uuid()
    session = make_async_session(execute_scalars=[event_id])

    result = run(
        read.get_event_ids(
            session,
            statuses=(EventStatus.ACTIVE,),
            order_by=EventOrder.IMPORTANCE,
            limit=10,
        )
    )

    assert result == [event_id]
    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "events.importance_score DESC" in sql


def test_get_events_with_members_fetches_snapshots_and_labels_in_one_query() -> None:
    event_id = make_uuid()
    empty_event_id = make_uuid()
    article_id = make_uuid()
    family_id = make_uuid()
    excluded_id = make_uuid()
    rows = [
        SimpleNamespace(
            id=event_id,
            category="CONFLICT",
            ai_headline="Headline",
            ai_summary="Summary",
            impact_level=ImpactLevel.MAJOR,
            scope=EventScope.CITY,
            importance_score=74.5,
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
            importance_score=12.0,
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
        read.get_events_with_members(
            session,
            statuses=(EventStatus.ACTIVE, EventStatus.STALE),
            unhashed_only=True,
            exclude={excluded_id},
            order_by=EventOrder.IMPORTANCE,
            limit=25,
        )
    )

    session.execute.assert_awaited_once()
    assert len(batch) == 2
    assert isinstance(batch[0], EventWithMembers)
    assert isinstance(batch[0].event, EventSnapshot)
    assert batch[0].event.has_location is True
    assert batch[0].event.importance_score == 74.5
    assert batch[0].event.locations == ({"name": "Geneva", "country_code": "CH"},)
    assert len(batch[0].members) == 1
    member = batch[0].members[0]
    assert isinstance(member, LabeledMember)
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
    assert "WITH selected_events AS" in sql
    assert "LATERAL" in sql
    assert "LIMIT" in sql
    assert "selected_events.importance_score DESC" in sql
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
    assert run(read.get_events_with_members(empty_session, statuses=())) == []
    assert run(read.get_events_with_members(empty_session, event_ids=())) == []
    empty_session.execute.assert_not_awaited()


def test_get_events_with_members_filters_explicit_event_ids() -> None:
    event_id = make_uuid()
    session = make_async_session(execute_all=[])

    assert run(read.get_events_with_members(session, event_ids=[event_id])) == []
    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "events.id IN" in sql


def test_active_event_states_and_get_event_state() -> None:
    from hermes_db.enums import SelectionTier, VerificationStatus

    event_id = make_uuid()
    after_id = make_uuid()
    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
    row = MagicMock()
    row.tuple.return_value = (
        event_id,
        ImpactLevel.MAJOR,
        VerificationStatus.CORROBORATED,
        now,
        None,
        SelectionTier.PRIMARY,
    )
    session = make_async_session(execute_all=[row])

    states = run(read.active_event_states(session, after_id=after_id, limit=25))

    assert states == [
        read.EventState(
            id=event_id,
            impact_level=ImpactLevel.MAJOR,
            verification_status=VerificationStatus.CORROBORATED,
            latest_published_at=now,
            event_time=None,
            selection_tier=SelectionTier.PRIMARY,
        )
    ]
    list_sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "events.merged_into_id IS NULL" in list_sql
    assert "events.id >" in list_sql
    assert "ORDER BY events.id" in list_sql

    single_session = make_async_session()
    single_session.execute.return_value.first.return_value = row
    assert run(read.get_event_state(single_session, event_id)) == states[0]

    missing_session = make_async_session()
    missing_session.execute.return_value.first.return_value = None
    assert run(read.get_event_state(missing_session, event_id)) is None

