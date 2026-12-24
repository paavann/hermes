"""Shared prompt-side projections for event judging."""

from __future__ import annotations
from collections.abc import Iterable, Mapping, Sequence
from hermes_ai import PairSide, RelationshipEventSide, ThreadEventSide, ThreadSide
from hermes_db.queries.events import EventPairState, RelationshipAnchorEvent
from hermes_db.services import ThreadEventSnapshot, ThreadMatch
from hermes_worker.services.actors import actor_name_keys, format_actor_label


MAX_ACTOR_LABELS = 8


def actor_labels(actors: Sequence[Mapping[str, object]]) -> list[str]:
    """Format up to eight non-empty actor labels for a pair-judge prompt."""
    return [
        label
        for actor in actors[:MAX_ACTOR_LABELS]
        if (label := format_actor_label(actor))
    ]


def entities_with_actors(
    entities: Iterable[str],
    actors: Sequence[Mapping[str, object]],
) -> set[str]:
    """Union event entities with normalized actor name keys."""
    return set(entities) | actor_name_keys(actors)


def event_pair_side(state: EventPairState, entities: Iterable[str]) -> PairSide:
    occurred_at = state.event_time or state.latest_published_at
    summary = state.ai_summary
    return PairSide(
        headline=state.ai_headline[:500],
        fact=(summary or "")[:400] or None,
        summary=summary,
        entities=sorted(entities)[:8],
        actors=actor_labels(state.actors),
        location=state.location_name,
        occurred_at=occurred_at.isoformat() if occurred_at is not None else None,
        category=state.category,
    )


def thread_event_side(event: ThreadEventSnapshot) -> ThreadEventSide:
    location = event.locations[0] if event.locations else None
    occurred_at = event.event_time or event.latest_published_at
    return ThreadEventSide(
        headline=event.ai_headline[:500],
        summary=event.ai_summary,
        entities=sorted(event.entities)[:8],
        location=location,
        occurred_at=occurred_at.isoformat() if occurred_at is not None else None,
        category=event.category,
    )


def thread_side(match: ThreadMatch) -> ThreadSide:
    candidate = match.candidate
    return ThreadSide(
        name=candidate.name,
        description=candidate.description,
        entities=sorted(candidate.entities)[:12],
        last_event_at=(
            candidate.last_event_at.isoformat()
            if candidate.last_event_at is not None
            else None
        ),
        event_count=candidate.event_count,
    )


def relationship_event_side(event: RelationshipAnchorEvent) -> RelationshipEventSide:
    occurred_at = (
        event.event_time or event.latest_published_at or event.first_reported_at
    )
    return RelationshipEventSide(
        headline=event.ai_headline[:500],
        summary=event.ai_summary,
        entities=sorted(event.entities)[:10],
        actors=actor_labels(event.actors),
        location=event.location_name,
        country_code=event.country_code,
        occurred_at=occurred_at.isoformat(),
        category=event.category,
    )
