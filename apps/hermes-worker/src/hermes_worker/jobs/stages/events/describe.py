from __future__ import annotations
import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hermes_ai import (
    DescribeEventInput,
    DescribeExtractor,
    DescribeMemberFact,
    EventDescription,
    EventDescriptionBatchResponse,
    GeocodingResult,
)
from hermes_db.enums import EventScope, EventStatus, ImpactLevel
from hermes_db.queries.events import read, write
from hermes_db.queries.events.assignment import member_hash
from hermes_db.queries.events.membership import LabeledMember
from hermes_db.queries.events.read import (
    EventOrder,
    EventSnapshot,
    EventWithMembers,
)
from hermes_db.queries.events.write import EventUpdate, EventValues
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.stages.types import StageName, StageStats


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _EventDraft:
    id: uuid.UUID
    category: str
    ai_headline: str
    ai_summary: str | None
    impact_level: ImpactLevel
    scope: EventScope
    importance_score: float
    has_location: bool
    location_name: str | None
    country_code: str | None
    locations: list[dict[str, object]]
    actors: list[dict[str, object]]
    location: str | None = None
    clear_location: bool = False

    @classmethod
    def from_snapshot(cls, event: EventSnapshot) -> _EventDraft:
        return cls(
            id=event.id,
            category=event.category,
            ai_headline=event.ai_headline,
            ai_summary=event.ai_summary,
            impact_level=event.impact_level,
            scope=event.scope,
            importance_score=event.importance_score,
            has_location=event.has_location,
            location_name=event.location_name,
            country_code=event.country_code,
            locations=[dict(loc) for loc in event.locations],
            actors=[dict(actor) for actor in event.actors],
        )


@dataclass(frozen=True, slots=True)
class _EventFacts:
    event: _EventDraft
    members: tuple[LabeledMember, ...]
    hash: str


class DescribeStage:
    name = StageName.DESCRIBE

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()
        settings = ctx.settings
        processed: set[uuid.UUID] = set()
        batch_size = settings.EVENT_DESCRIBE_BATCH_SIZE
        selection_limit = (
            batch_size
            * settings.EVENT_DESCRIBE_CONCURRENCY
            * settings.EVENT_DESCRIBE_WINDOW_MULTIPLIER
        )
        semaphore = asyncio.Semaphore(settings.EVENT_DESCRIBE_CONCURRENCY)
        geocode_cache: dict[tuple[str, str | None], GeocodingResult | None] = {}

        rounds = 0
        exhausted_ids = False
        while rounds < settings.EVENT_DESCRIBE_MAX_ROUNDS:
            if ctx.budget.remaining_llm_calls <= 0:
                stats.add("budget_exhausted")
                break

            current_limit = min(
                selection_limit,
                ctx.budget.remaining_llm_calls * batch_size,
            )
            async with ctx.session_factory() as session:
                batch_items = await read.get_events_with_members(
                    session,
                    statuses=(EventStatus.ACTIVE, EventStatus.STALE),
                    unhashed_only=True,
                    exclude=processed,
                    order_by=EventOrder.RECENT,
                    limit=current_limit,
                )
            stats.add("candidates", len(batch_items))
            if not batch_items:
                exhausted_ids = True
                break

            processed.update(item.event.id for item in batch_items)
            rounds += 1

            facts = _build_facts(batch_items)
            stats.add("loaded", len(facts))
            if not facts:
                if len(batch_items) < current_limit:
                    exhausted_ids = True
                    break
                continue

            batches = [
                facts[offset : offset + batch_size]
                for offset in range(0, len(facts), batch_size)
            ]
            available = min(len(batches), ctx.budget.remaining_llm_calls)
            if available < len(batches):
                stats.add("budget_exhausted")
                batches = batches[:available]
            if not batches:
                break

            ctx.budget.reserve_llm_calls(len(batches))
            stats.add("describe_calls", len(batches))
            describer = ctx.require_ai().describer

            async def _describe_one(
                batch: Sequence[_EventFacts],
                extractor: DescribeExtractor,
            ) -> tuple[Sequence[_EventFacts], EventDescriptionBatchResponse | None]:
                inputs = [
                    _describe_input(index, item, settings)
                    for index, item in enumerate(batch)
                ]
                async with semaphore:
                    return batch, await extractor.describe(inputs)

            tasks = [
                asyncio.create_task(_describe_one(batch, describer))
                for batch in batches
            ]
            try:
                for done in asyncio.as_completed(tasks):
                    batch, response = await done
                    await self._process_batch(
                        ctx,
                        batch,
                        response,
                        stats,
                        geocode_cache=geocode_cache,
                    )
            finally:
                pending_tasks = [task for task in tasks if not task.done()]
                for task in pending_tasks:
                    task.cancel()
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)

            if len(batch_items) < current_limit and available == len(batches):
                exhausted_ids = True
                break

        if rounds >= settings.EVENT_DESCRIBE_MAX_ROUNDS:
            stats.add("max_rounds")
        has_unhashed = (
            stats.counters.get("describe_failed", 0) > 0
            or stats.counters.get("described_fallback", 0) > 0
        )
        if not has_unhashed and (
            exhausted_ids
            or (
                stats.counters.get("budget_exhausted", 0) == 0
                and stats.counters.get("max_rounds", 0) == 0
            )
        ):
            stats.add("pending_remaining", 0)
        else:
            async with ctx.session_factory() as session:
                pending = await read.count_events(
                    session,
                    statuses=(EventStatus.ACTIVE, EventStatus.STALE),
                    unhashed_only=True,
                )
            stats.add("pending_remaining", pending)
        return stats

    @staticmethod
    async def _process_batch(
        ctx: JobContext,
        facts: Sequence[_EventFacts],
        response: EventDescriptionBatchResponse | None,
        stats: StageStats,
        *,
        geocode_cache: dict[tuple[str, str | None], GeocodingResult | None]
        | None = None,
    ) -> None:
        if response is None:
            stats.add("describe_failed")
            return

        settings = ctx.settings
        by_index = {
            description.index: description for description in response.descriptions
        }
        now = datetime.now(UTC)
        updates: list[EventUpdate] = []
        for index, item in enumerate(facts):
            event = item.event
            before = _material_state(event)
            previous_location = event.location_name
            description = by_index.get(index)
            if description is None:
                _apply_fallback(event, item, settings)
                stats.add("described_fallback")
            else:
                _apply_description(event, description, item.members, settings)
                stats.add("described_llm")

            if event.location_name and (
                description is not None
                or event.location_name != previous_location
                or not event.has_location
            ):
                geocoded = await _geocode_event(
                    ctx,
                    event,
                    stats,
                    cache=geocode_cache,
                )
                if not geocoded and (
                    description is not None or event.location_name != previous_location
                ):
                    event.location = None
                    event.clear_location = True

            if event.actors and (
                description is not None
                or any(
                    actor.get("latitude") is None
                    for actor in event.actors
                    if _actor_query_target(actor, event) is not None
                )
            ):
                await _geocode_actors(
                    ctx,
                    event,
                    stats,
                    cache=geocode_cache,
                )

            values: EventValues = {
                "ai_headline": event.ai_headline,
                "ai_summary": event.ai_summary,
                "impact_level": event.impact_level,
                "scope": event.scope,
                "locations": event.locations,
                "location_name": event.location_name,
                "country_code": event.country_code,
                "actors": event.actors,
                "last_updated_at": now,
            }
            if description is not None:
                values["member_hash"] = item.hash
            if event.location is not None:
                values["location"] = event.location
            elif event.clear_location:
                values["location"] = None

            updates.append(
                EventUpdate(
                    event_id=event.id,
                    values=values,
                    bump_version=_material_state(event) != before,
                )
            )

        if updates:
            async with ctx.session_factory() as session:
                await write.update_events(session, updates)
                await session.commit()


def _material_state(event: _EventDraft) -> tuple[object, ...]:
    return (
        event.ai_headline,
        event.ai_summary,
        event.impact_level,
        event.scope,
        event.location_name,
        event.country_code,
        tuple(event.locations),
        tuple(event.actors),
        event.location,
        event.clear_location,
    )


def _country_code(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 2:
        return value.upper()
    return None


def _set_primary_location(
    event: _EventDraft,
    locations: list[dict[str, object]],
) -> None:
    event.locations = locations
    if not locations:
        return
    name = locations[0]["name"]
    if isinstance(name, str):
        event.location_name = name
    code = _country_code(locations[0]["country_code"])
    if code is not None:
        event.country_code = code


_UNSCORED_PRIORITY: dict[ImpactLevel, float] = {
    ImpactLevel.CRITICAL: 70.0,
    ImpactLevel.MAJOR: 55.0,
    ImpactLevel.MODERATE: 40.0,
    ImpactLevel.MINOR: 25.0,
}


def _build_facts(items: Sequence[EventWithMembers]) -> list[_EventFacts]:
    facts: list[_EventFacts] = []
    for item in items:
        fact_members = [
            member for member in item.members if member.fact and member.fact.strip()
        ]
        if not fact_members:
            continue
        event_members = _one_per_family(fact_members)
        facts.append(
            _EventFacts(
                event=_EventDraft.from_snapshot(item.event),
                members=tuple(event_members),
                hash=member_hash([member.article_id for member in event_members]),
            )
        )

    def _priority_key(fact: _EventFacts) -> tuple[float, int, float, uuid.UUID]:
        score = fact.event.importance_score
        if score <= 0:
            score = _UNSCORED_PRIORITY.get(fact.event.impact_level, 25.0) + (
                min(len(fact.members), 5) * 3.0
            )
        latest = max(
            (m.published_at for m in fact.members if m.published_at is not None),
            default=None,
        )
        return (
            -score,
            -len(fact.members),
            -(latest.timestamp() if latest is not None else 0.0),
            fact.event.id,
        )

    facts.sort(key=_priority_key)
    return facts


def _one_per_family(members: Sequence[LabeledMember]) -> list[LabeledMember]:
    best_by_family: dict[uuid.UUID, LabeledMember] = {}
    ordered = sorted(
        members,
        key=lambda m: (
            not (m.fact and m.fact.strip()),
            -(bool(m.locations) + bool(m.entities) + bool(m.scale_facts)),
            -len((m.fact or "").strip()),
            m.published_at is None,
            m.published_at or datetime.min.replace(tzinfo=UTC),
            m.article_id,
        ),
    )
    for member in ordered:
        best_by_family.setdefault(member.family_id or member.article_id, member)

    return sorted(
        best_by_family.values(),
        key=lambda m: (
            m.published_at is None,
            m.published_at or datetime.min.replace(tzinfo=UTC),
            m.article_id,
        ),
    )


def _describe_input(
    index: int,
    item: _EventFacts,
    settings: Settings,
) -> DescribeEventInput:
    max_families = settings.EVENT_DESCRIBE_MAX_FAMILIES
    members = item.members
    if len(members) > max_families:
        if max_families == 1:
            members = members[-1:]
        else:
            members = (members[0], *members[-(max_families - 1) :])
    return DescribeEventInput(
        index=index,
        category=item.event.category,
        facts=[
            DescribeMemberFact(
                fact=member.fact or "",
                source=(member.source_name or "unknown")[:120],
                published_at=(
                    member.published_at.isoformat()
                    if member.published_at is not None
                    else None
                ),
                entities=[
                    name.strip()
                    for entity in member.entities
                    if isinstance((name := entity.get("name")), str) and name.strip()
                ][:8],
                locations=[
                    name.strip()
                    for location in member.locations
                    if isinstance((name := location.get("name")), str) and name.strip()
                ][: settings.EVENT_DESCRIBE_MAX_LOCATIONS],
                scale_facts={
                    key: value
                    for key, value in member.scale_facts
                    if isinstance(value, (str, int, float, bool))
                },
            )
            for member in members
        ],
    )


def _apply_description(
    event: _EventDraft,
    description: EventDescription,
    members: Sequence[LabeledMember],
    settings: Settings,
) -> None:
    event.ai_headline = description.headline[
        : settings.EVENT_DESCRIBE_MAX_HEADLINE_CHARS
    ]
    event.ai_summary = description.summary[: settings.EVENT_DESCRIBE_MAX_SUMMARY_CHARS]
    event.impact_level = ImpactLevel(description.impact_level.value)
    event.scope = EventScope(description.scope.value)
    locations = [
        {
            "name": location.name[:255],
            "country_code": _country_code(location.country_code),
        }
        for location in description.locations[: settings.EVENT_DESCRIBE_MAX_LOCATIONS]
        if location.name.strip()
    ]
    if not locations:
        locations = _member_locations(
            members,
            max_locations=settings.EVENT_DESCRIBE_MAX_LOCATIONS,
        )
    _set_primary_location(event, locations)

    actors: list[dict[str, object]] = []
    seen_actors: set[tuple[str, str]] = set()
    for actor in description.actors[: settings.EVENT_DESCRIBE_MAX_ACTORS]:
        actor_name = " ".join(actor.name.split())[:120]
        if not actor_name:
            continue
        dedupe_key = (actor_name.casefold(), actor.role.value)
        if dedupe_key in seen_actors:
            continue
        seen_actors.add(dedupe_key)
        actors.append(
            {
                "name": actor_name,
                "kind": actor.kind.value,
                "role": actor.role.value,
                "location_name": (
                    actor.location_name[:160] if actor.location_name else None
                ),
                "country_code": _country_code(actor.country_code),
                "latitude": None,
                "longitude": None,
            }
        )
    event.actors = actors


def _apply_fallback(
    event: _EventDraft,
    item: _EventFacts,
    settings: Settings,
) -> None:
    facts = [member.fact for member in item.members if member.fact]
    headline_limit = settings.EVENT_DESCRIBE_MAX_HEADLINE_CHARS
    headline = " ".join((facts[0] if facts else event.ai_headline).split())
    if len(headline) > headline_limit:
        headline = headline[: headline_limit - 3].rstrip() + "..."
    event.ai_headline = headline
    if facts:
        event.ai_summary = " ".join(facts[:2])[
            : settings.EVENT_DESCRIBE_MAX_SUMMARY_CHARS
        ]
    locations = _member_locations(
        item.members,
        max_locations=settings.EVENT_DESCRIBE_MAX_LOCATIONS,
    )
    if locations:
        _set_primary_location(event, locations)
    if not event.actors:
        event.actors = _member_actors(
            item.members,
            max_actors=settings.EVENT_DESCRIBE_MAX_ACTORS,
        )


def _actor_query_target(
    actor: dict[str, object],
    event: _EventDraft,
) -> tuple[str, str | None] | None:
    """Return a clean geocoding query for cross-border actor origins."""
    raw_loc = actor.get("location_name")
    raw_name = actor.get("name")
    kind = str(actor.get("kind") or "").upper()
    loc_name: str | None = None
    if isinstance(raw_loc, str) and raw_loc.strip():
        loc_name = raw_loc.strip()
    elif kind == "STATE" and isinstance(raw_name, str) and raw_name.strip():
        loc_name = raw_name.strip()
    if loc_name is None:
        return None
    actor_cc = _country_code(actor.get("country_code"))
    event_cc = _country_code(event.country_code)
    event_loc = (event.location_name or "").strip().casefold()
    same_country = (
        actor_cc is not None and event_cc is not None and actor_cc == event_cc
    )
    same_place = bool(event_loc) and loc_name.casefold() == event_loc
    if same_place or (same_country and (raw_loc is None or kind == "STATE")):
        return None
    return loc_name[:160], actor_cc


async def _geocode_actors(
    ctx: JobContext,
    event: _EventDraft,
    stats: StageStats,
    *,
    cache: dict[tuple[str, str | None], GeocodingResult | None] | None = None,
) -> None:
    if not event.actors:
        return
    geocoder = ctx.require_geocoder()
    max_lookups = ctx.settings.EVENT_DESCRIBE_MAX_ACTOR_GEOCODES
    resolved = cache if cache is not None else {}
    counted: set[tuple[str, str | None]] = set()
    lookups = 0
    updated: list[dict[str, object]] = []

    for actor in event.actors:
        entry = dict(actor)
        entry["latitude"] = None
        entry["longitude"] = None
        target = _actor_query_target(entry, event)
        if target is not None:
            cache_key = (target[0].casefold(), target[1])
            if cache_key not in resolved:
                if lookups >= max_lookups:
                    updated.append(entry)
                    continue
                lookups += 1
                resolved[cache_key] = await geocoder.geocode(
                    target[0],
                    country_code=target[1],
                )
            result = resolved[cache_key]
            if cache_key not in counted:
                counted.add(cache_key)
                stats.add(
                    "actor_geocoded" if result is not None else "actor_geocode_miss"
                )
            if result is not None:
                entry["latitude"] = result.latitude
                entry["longitude"] = result.longitude
                if not entry.get("location_name"):
                    entry["location_name"] = target[0]
        updated.append(entry)

    event.actors = updated


def _member_actors(
    members: Sequence[LabeledMember],
    *,
    max_actors: int,
) -> list[dict[str, object]]:
    actors: list[dict[str, object]] = []
    seen: set[str] = set()
    for member in members:
        for entity in member.entities:
            raw_kind = str(entity.get("kind") or "").upper()
            if raw_kind not in {"PERSON", "ORGANIZATION"}:
                continue
            raw_name = entity.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            cleaned = " ".join(raw_name.split())[:120]
            key = cleaned.casefold()
            if key in seen:
                continue
            seen.add(key)
            actors.append(
                {
                    "name": cleaned,
                    "kind": raw_kind,
                    "role": "PARTICIPANT",
                    "location_name": None,
                    "country_code": None,
                    "latitude": None,
                    "longitude": None,
                }
            )
            if len(actors) >= max_actors:
                return actors
    return actors


async def _geocode_event(
    ctx: JobContext,
    event: _EventDraft,
    stats: StageStats,
    *,
    cache: dict[tuple[str, str | None], GeocodingResult | None] | None = None,
) -> bool:
    candidates: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for location in event.locations:
        name = location.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        cleaned = name.strip()
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        candidates.append((cleaned, _country_code(location.get("country_code"))))
    if event.location_name and event.location_name.strip():
        cleaned = event.location_name.strip()
        if cleaned.casefold() not in seen:
            candidates.insert(0, (cleaned, event.country_code))

    if not candidates:
        return False

    geocoder = ctx.require_geocoder()
    resolved = cache if cache is not None else {}
    for name, code in candidates[: ctx.settings.EVENT_DESCRIBE_MAX_LOCATIONS]:
        effective = code or event.country_code
        cache_key = (name.casefold(), _country_code(effective))
        if cache_key not in resolved:
            resolved[cache_key] = await geocoder.geocode(
                name,
                country_code=effective,
            )
        geocoded = resolved[cache_key]
        if geocoded is None:
            stats.add("geocode_miss")
            continue
        event.location = f"SRID=4326;POINT({geocoded.longitude} {geocoded.latitude})"
        event.location_name = name[:255]
        if effective is not None:
            event.country_code = effective
        stats.add("geocoded")
        return True
    return False


def _member_locations(
    members: Sequence[LabeledMember],
    *,
    max_locations: int,
) -> list[dict[str, object]]:
    merged: list[dict[str, object]] = []
    seen: set[str] = set()
    for member in members:
        for location in member.locations:
            name = location.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            key = name.strip().casefold()
            if key in seen:
                continue
            seen.add(key)
            merged.append(
                {
                    "name": name.strip()[:255],
                    "country_code": _country_code(location.get("country_code")),
                }
            )
            if len(merged) == max_locations:
                return merged
    return merged
