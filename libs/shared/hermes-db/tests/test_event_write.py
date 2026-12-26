"""Write-side tests for :mod:`hermes_db.queries.events.write`."""

import uuid
from datetime import UTC, datetime, timedelta, timezone

from conftest import make_async_session, run
from sqlalchemy.dialects import postgresql

from hermes_db.enums import EventScope, EventStatus, ImpactLevel
from hermes_db.queries.events.write import EventUpdate, EventValues, update_events


def test_update_events_applies_partial_patches_and_optional_version_bump() -> None:
    offset_tz = timezone(timedelta(hours=2))
    first_now = datetime(2026, 5, 1, 14, 0, tzinfo=offset_tz)
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()
    session = make_async_session()

    first_values: EventValues = {
        "ai_headline": "Updated",
        "ai_summary": "Updated summary.",
        "impact_level": ImpactLevel.MAJOR,
        "scope": EventScope.CITY,
        "locations": [{"name": "Kyiv", "country_code": "UA"}],
        "location_name": "Kyiv",
        "country_code": "UA",
        "actors": [],
        "member_hash": "h1",
        "location": "SRID=4326;POINT(30.52 50.45)",
        "last_updated_at": first_now,
    }
    second_values: EventValues = {
        "location": None,
        "status": EventStatus.ACTIVE,
    }

    run(
        update_events(
            session,
            [
                EventUpdate(event_id=first_id, values=first_values, bump_version=True),
                EventUpdate(
                    event_id=second_id, values=second_values, bump_version=False
                ),
            ],
        )
    )

    assert session.execute.await_count == 2
    first_compiled = (
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    first_sql = str(first_compiled)
    assert "ST_GeomFromEWKT" in first_sql
    assert "events.version + " in first_sql
    assert first_compiled.params["last_updated_at"] == datetime(
        2026, 5, 1, 12, 0, tzinfo=UTC
    )

    second_compiled = (
        session.execute.call_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    second_sql = str(second_compiled)
    assert "location=" in second_sql
    assert second_compiled.params["location"] is None
    assert "events.version" not in second_sql
    assert "ai_headline" not in second_sql


def test_update_events_skips_empty_patches_and_supports_version_only() -> None:
    session = make_async_session()
    event_id = uuid.uuid4()

    run(
        update_events(
            session,
            [
                EventUpdate(event_id=event_id, values={}, bump_version=False),
                EventUpdate(event_id=event_id, values={}, bump_version=True),
            ],
        )
    )

    assert session.execute.await_count == 1
    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "events.version + " in sql


def test_write_event_assessments_uses_single_values_update() -> None:
    from hermes_db.enums import SelectionTier
    from hermes_db.queries.events.write import EventAssessment, write_event_assessments

    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
    empty_session = make_async_session()
    run(write_event_assessments(empty_session, (), score_version="score-v2", now=now))
    empty_session.execute.assert_not_awaited()

    session = make_async_session()
    assessments = [
        EventAssessment(
            event_id=uuid.uuid4(),
            importance_score=72.5,
            score_breakdown={"score": 72.5},
            selection_tier=SelectionTier.PRIMARY,
            selection_reason="initial_primary",
        ),
        EventAssessment(
            event_id=uuid.uuid4(),
            importance_score=18.0,
            score_breakdown={"score": 18.0},
            selection_tier=SelectionTier.DROP,
            selection_reason="initial_drop",
        ),
    ]

    run(
        write_event_assessments(
            session,
            assessments,
            score_version="score-v2",
            now=now,
        )
    )

    assert session.execute.await_count == 1
    sql = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "UPDATE events SET" in sql
    assert "FROM (VALUES" in sql
    assert "event_assessments" in sql

