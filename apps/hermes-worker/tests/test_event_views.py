"""Unit tests for shared event-side prompt projections."""

import uuid
from datetime import UTC, datetime
from hermes_db.enums import EventStatus, ThreadKind, ThreadStatus
from hermes_db.queries.events import EventPairState, RelationshipAnchorEvent
from hermes_db.services import ThreadCandidate, ThreadEventSnapshot, ThreadMatch
from hermes_worker.services.event_views import (
    actor_labels,
    entities_with_actors,
    event_pair_side,
    relationship_event_side,
    thread_event_side,
    thread_side,
)


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 12, 20, 14, 0, tzinfo=UTC)


def _actors(count: int = 3) -> tuple[dict[str, object], ...]:
    return tuple({"name": f"Actor {index}"} for index in range(count))


def _event_state(**overrides: object) -> EventPairState:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "ai_headline": "Explosion hits market",
        "ai_summary": "An explosion struck the central market.",
        "category": "CONFLICT",
        "event_time": NOW,
        "latest_published_at": NOW,
        "first_reported_at": NOW,
        "location_name": "Kyiv",
        "article_count": 2,
        "status": EventStatus.ACTIVE,
        "actors": (),
    }
    values.update(overrides)
    return EventPairState(**values)


def _snapshot(**overrides: object) -> ThreadEventSnapshot:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "ai_headline": "Explosion hits market",
        "ai_summary": "An explosion struck the central market.",
        "category": "CONFLICT",
        "event_time": NOW,
        "latest_published_at": NOW,
        "first_reported_at": NOW,
        "importance_score": 70.0,
        "entities": frozenset({"kyiv", "mayor"}),
        "locations": ("Kyiv", "Lviv"),
    }
    values.update(overrides)
    return ThreadEventSnapshot(**values)


def _thread_match(**overrides: object) -> ThreadMatch:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "name": "Kyiv strikes",
        "description": "Escalating strikes on Kyiv.",
        "kind": ThreadKind.DEVELOPING,
        "status": ThreadStatus.ACTIVE,
        "importance": 75.0,
        "event_count": 3,
        "last_event_at": NOW,
        "entities": frozenset({"kyiv", "mayor"}),
    }
    values.update(overrides)
    return ThreadMatch(
        candidate=ThreadCandidate(**values),
        score=0.9,
        embedding_similarity=0.9,
        entity_similarity=0.8,
    )


def _anchor(**overrides: object) -> RelationshipAnchorEvent:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "ai_headline": "Explosion hits market",
        "ai_summary": "An explosion struck the central market.",
        "category": "CONFLICT",
        "first_reported_at": NOW,
        "event_time": NOW,
        "latest_published_at": LATER,
        "location_name": "Kyiv",
        "country_code": "UA",
        "version": 3,
        "entities": frozenset({"kyiv", "mayor"}),
        "actors": (),
    }
    values.update(overrides)
    return RelationshipAnchorEvent(**values)


class TestActorLabels:
    def test_formats_metadata_and_drops_blank_names(self) -> None:
        labels = actor_labels(
            (
                {
                    "name": "Mayor",
                    "kind": "person",
                    "role": "official",
                    "country_code": "ua",
                },
                {"name": "   "},
                {"name": "Army", "kind": "org"},
            )
        )

        assert labels == ["Mayor (PERSON/OFFICIAL/UA)", "Army (ORG)"]

    def test_caps_at_eight_labels(self) -> None:
        labels = actor_labels(_actors(count=10))

        assert len(labels) == 8
        assert labels[0] == "Actor 0"
        assert labels[-1] == "Actor 7"


class TestEntitiesWithActors:
    def test_unions_entities_with_normalized_actor_names(self) -> None:
        entities = entities_with_actors(
            ["kyiv", "the mayor"],
            (
                {"name": "  The  Mayor "},
                {"name": "Army"},
                {"name": ""},
            ),
        )

        assert entities == {"kyiv", "the mayor", "army"}

    def test_handles_empty_inputs(self) -> None:
        assert entities_with_actors((), ()) == set()


class TestEventPairSide:
    def test_projects_fields_and_truncates(self) -> None:
        state = _event_state(
            ai_headline="h" * 600,
            ai_summary="s" * 500,
            actors=(
                {"name": "Mayor", "kind": "person"},
                {"name": "Army"},
            ),
        )
        entities = frozenset(
            {
                "zeta",
                "alpha",
                "beta",
                "gamma",
                "delta",
                "epsilon",
                "eta",
                "theta",
                "iota",
            }
        )

        side = event_pair_side(state, entities)

        assert side.headline == "h" * 500
        assert side.summary == "s" * 500
        assert side.fact == "s" * 400
        assert side.entities == sorted(entities)[:8]
        assert side.actors == ["Mayor (PERSON)", "Army"]
        assert side.location == "Kyiv"
        assert side.occurred_at == NOW.isoformat()
        assert side.category == "CONFLICT"

    def test_uses_latest_published_and_omits_missing_summary(self) -> None:
        state = _event_state(
            ai_summary=None,
            event_time=None,
            latest_published_at=LATER,
        )

        side = event_pair_side(state, frozenset())

        assert side.fact is None
        assert side.summary is None
        assert side.occurred_at == LATER.isoformat()

    def test_occurred_at_is_none_without_timestamps(self) -> None:
        state = _event_state(event_time=None, latest_published_at=None)

        assert event_pair_side(state, frozenset()).occurred_at is None


class TestThreadSides:
    def test_event_side_uses_first_location_and_sorted_entities(self) -> None:
        event = _snapshot(
            entities=frozenset(
                {
                    "zeta",
                    "alpha",
                    "beta",
                    "gamma",
                    "delta",
                    "epsilon",
                    "eta",
                    "theta",
                    "iota",
                }
            ),
        )

        side = thread_event_side(event)

        assert side.headline == "Explosion hits market"
        assert side.summary == "An explosion struck the central market."
        assert side.entities == sorted(event.entities)[:8]
        assert side.location == "Kyiv"
        assert side.occurred_at == NOW.isoformat()
        assert side.category == "CONFLICT"

    def test_event_side_handles_missing_location_and_times(self) -> None:
        event = _snapshot(
            locations=(),
            event_time=None,
            latest_published_at=None,
        )

        side = thread_event_side(event)

        assert side.location is None
        assert side.occurred_at is None

    def test_thread_side_includes_metadata_and_caps_entities(self) -> None:
        match = _thread_match(
            entities=frozenset(f"entity-{index}" for index in range(15)),
        )

        side = thread_side(match)

        assert side.name == "Kyiv strikes"
        assert side.description == "Escalating strikes on Kyiv."
        assert side.entities == sorted(match.candidate.entities)[:12]
        assert side.last_event_at == NOW.isoformat()
        assert side.event_count == 3

    def test_thread_side_handles_missing_last_event(self) -> None:
        side = thread_side(_thread_match(last_event_at=None))

        assert side.last_event_at is None


class TestRelationshipEventSide:
    def test_projects_fields_and_prefers_event_time(self) -> None:
        anchor = _anchor(
            ai_headline="h" * 600,
            actors=({"name": "Mayor", "kind": "person"},),
            entities=frozenset(
                {
                    "zeta",
                    "alpha",
                    "beta",
                    "gamma",
                    "delta",
                    "epsilon",
                    "eta",
                    "theta",
                    "iota",
                    "kappa",
                    "lambda",
                }
            ),
        )

        side = relationship_event_side(anchor)

        assert side.headline == "h" * 500
        assert side.summary == "An explosion struck the central market."
        assert side.entities == sorted(anchor.entities)[:10]
        assert side.actors == ["Mayor (PERSON)"]
        assert side.location == "Kyiv"
        assert side.country_code == "UA"
        assert side.occurred_at == NOW.isoformat()
        assert side.category == "CONFLICT"

    def test_falls_back_to_latest_published_then_first_reported(self) -> None:
        with_latest = _anchor(event_time=None, latest_published_at=LATER)
        only_first = _anchor(event_time=None, latest_published_at=None)

        assert relationship_event_side(with_latest).occurred_at == LATER.isoformat()
        assert relationship_event_side(only_first).occurred_at == NOW.isoformat()
