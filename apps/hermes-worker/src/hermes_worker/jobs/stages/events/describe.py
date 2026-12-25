from __future__ import annotations
import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from hermes_ai import (
    DescribeEventInput,
    DescribeExtractor,
    DescribeMemberFact,
    EventDescription,
    GeocodingResult,
    GeocodingService,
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


class _DescribeTarget(Protocol):
    ai_headline: str
    ai_summary: str | None
    impact_level: ImpactLevel
    scope: EventScope
    location_name: str | None
    country_code: str | None
    locations: list[dict[str, object]]
    actors: list[dict[str, object]]
    location: str | None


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
        geocode_lock = asyncio.Lock()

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
            await asyncio.gather(
                *(
                    self._run_limited_batch(
                        semaphore,
                        ctx,
                        describer,
                        batch,
                        stats,
                        geocode_lock=geocode_lock,
                    )
                    for batch in batches
                )
            )
            if len(batch_items) < current_limit and available == len(batches):
                exhausted_ids = True
                break

        if rounds >= settings.EVENT_DESCRIBE_MAX_ROUNDS:
            stats.add("max_rounds")
        if exhausted_ids or (
            stats.counters.get("describe_failed", 0) == 0
            and stats.counters.get("budget_exhausted", 0) == 0
            and stats.counters.get("max_rounds", 0) == 0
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

    async def _run_limited_batch(
        self,
        semaphore: asyncio.Semaphore,
        ctx: JobContext,
        describer: DescribeExtractor,
        batch: Sequence[_EventFacts],
        stats: StageStats,
        *,
        geocode_lock: asyncio.Lock,
    ) -> None:
        async with semaphore:
            await self._describe_batch(
                ctx,
                describer,
                batch,
                stats,
                geocode_lock=geocode_lock,
            )

    @staticmethod
    async def _describe_batch(
        ctx: JobContext,
        describer: DescribeExtractor,
        facts: Sequence[_EventFacts],
        stats: StageStats,
        *,
        geocode_lock: asyncio.Lock | None = None,
    ) -> None:
        settings = ctx.settings
        inputs = [
            _describe_input(index, item, settings)
            for index, item in enumerate(facts)
        ]
        response = await describer.describe(inputs)
        if response is None:
            stats.add("describe_failed")
            return

        by_index = {
            description.index: description
            for description in response.descriptions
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
                    lock=geocode_lock,
                )
                if not geocoded and (
                    description is not None
                    or event.location_name != previous_location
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
                    lock=geocode_lock,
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
                "member_hash": item.hash,
                "last_updated_at": now,
            }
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
        [dict(loc) for loc in event.locations],
        [dict(actor) for actor in event.actors],
        event.location,
        event.clear_location,
    )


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
            # Keep the initial report plus the newest updates across the timeline.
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
    event: _DescribeTarget,
    description: EventDescription,
    members: Sequence[LabeledMember],
    settings: Settings,
) -> None:
    event.ai_headline = description.headline[: settings.EVENT_DESCRIBE_MAX_HEADLINE_CHARS]
    event.ai_summary = description.summary[: settings.EVENT_DESCRIBE_MAX_SUMMARY_CHARS]
    event.impact_level = ImpactLevel(description.impact_level.value)
    event.scope = EventScope(description.scope.value)
    locations = [
        {
            "name": location.name[:255],
            "country_code": (
                location.country_code.upper()
                if location.country_code is not None
                else None
            ),
        }
        for location in description.locations[: settings.EVENT_DESCRIBE_MAX_LOCATIONS]
        if location.name.strip()
    ]
    if not locations:
        locations = _member_locations(
            members,
            max_locations=settings.EVENT_DESCRIBE_MAX_LOCATIONS,
        )
    event.locations = locations
    if locations:
        name = locations[0]["name"]
        if isinstance(name, str):
            event.location_name = name
        code = locations[0]["country_code"]
        if isinstance(code, str) and len(code) == 2:
            event.country_code = code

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
                "country_code": (
                    actor.country_code.upper() if actor.country_code else None
                ),
                "latitude": None,
                "longitude": None,
            }
        )
    event.actors = actors


def _apply_fallback(
    event: _DescribeTarget,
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
        event.ai_summary = " ".join(facts[:2])[: settings.EVENT_DESCRIBE_MAX_SUMMARY_CHARS]
    locations = _member_locations(
        item.members,
        max_locations=settings.EVENT_DESCRIBE_MAX_LOCATIONS,
    )
    if locations:
        event.locations = locations
        name = locations[0]["name"]
        if isinstance(name, str):
            event.location_name = name
        code = locations[0]["country_code"]
        if isinstance(code, str) and len(code) == 2:
            event.country_code = code
    if not getattr(event, "actors", None):
        event.actors = _member_actors(
            item.members,
            max_actors=settings.EVENT_DESCRIBE_MAX_ACTORS,
        )


def _actor_query_target(
    actor: dict[str, object],
    event: _DescribeTarget,
) -> tuple[str, str | None] | None:
    """Return a clean geocoding query for cross-border actor origins."""
    raw_loc = actor.get("location_name")
    raw_name = actor.get("name")
    kind = str(actor.get("kind") or "").upper()
    loc_name = (
        raw_loc.strip()
        if isinstance(raw_loc, str) and raw_loc.strip()
        else (
            raw_name.strip()
            if kind == "STATE" and isinstance(raw_name, str) and raw_name.strip()
            else None
        )
    )
    if loc_name is None:
        return None
    raw_cc = actor.get("country_code")
    actor_cc = raw_cc.upper() if isinstance(raw_cc, str) and len(raw_cc) == 2 else None
    event_cc = (
        event.country_code.upper()
        if isinstance(event.country_code, str) and len(event.country_code) == 2
        else None
    )
    event_loc = (event.location_name or "").strip().casefold()
    same_country = actor_cc is not None and event_cc is not None and actor_cc == event_cc
    same_place = bool(event_loc) and loc_name.casefold() == event_loc
    if same_place or (same_country and (raw_loc is None or kind == "STATE")):
        return None
    return loc_name[:160], actor_cc


async def _geocode_locked(
    geocoder: GeocodingService,
    name: str,
    *,
    country_code: str | None,
    lock: asyncio.Lock | None,
) -> GeocodingResult | None:
    if lock is None:
        return await geocoder.geocode(name, country_code=country_code)
    # GeocodingService shares one cache session across batches, so serialize access.
    async with lock:
        return await geocoder.geocode(name, country_code=country_code)


async def _geocode_actors(
    ctx: JobContext,
    event: _DescribeTarget,
    stats: StageStats,
    *,
    lock: asyncio.Lock | None = None,
) -> None:
    """Populate external actor coordinates exclusively from GeocodingService."""
    if not event.actors:
        return
    geocoder = ctx.require_geocoder()
    max_lookups = ctx.settings.EVENT_DESCRIBE_MAX_ACTOR_GEOCODES
    local_cache: dict[tuple[str, str | None], GeocodingResult | None] = {}
    lookups = 0
    updated: list[dict[str, object]] = []

    for actor in event.actors:
        entry = dict(actor)
        target = _actor_query_target(entry, event)
        if target is None:
            entry["latitude"] = None
            entry["longitude"] = None
            updated.append(entry)
            continue
        if target not in local_cache:
            if lookups >= max_lookups:
                entry["latitude"] = None
                entry["longitude"] = None
                updated.append(entry)
                continue
            lookups += 1
            geocoded = await _geocode_locked(
                geocoder,
                target[0],
                country_code=target[1],
                lock=lock,
            )
            local_cache[target] = geocoded
            stats.add("actor_geocoded" if geocoded is not None else "actor_geocode_miss")
        result = local_cache[target]
        if result is not None:
            entry["latitude"] = result.latitude
            entry["longitude"] = result.longitude
            if not entry.get("location_name"):
                entry["location_name"] = target[0]
        else:
            entry["latitude"] = None
            entry["longitude"] = None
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
    event: _DescribeTarget,
    stats: StageStats,
    *,
    lock: asyncio.Lock | None = None,
) -> bool:
    """Resolve the first locatable candidate through the shared geocoder."""
    candidates: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for location in event.locations:
        name = location.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        key = name.strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        code = location.get("country_code")
        candidates.append(
            (
                name.strip(),
                code.upper() if isinstance(code, str) and len(code) == 2 else None,
            )
        )
    if event.location_name:
        key = event.location_name.strip().casefold()
        if key and key not in seen:
            candidates.insert(0, (event.location_name.strip(), event.country_code))

    geocoder = ctx.require_geocoder()
    for name, code in candidates[: ctx.settings.EVENT_DESCRIBE_MAX_LOCATIONS]:
        effective = code or event.country_code
        geocoded = await _geocode_locked(
            geocoder,
            name,
            country_code=effective,
            lock=lock,
        )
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
            code = location.get("country_code")
            merged.append(
                {
                    "name": name.strip()[:255],
                    "country_code": (
                        code.upper()
                        if isinstance(code, str) and len(code) == 2
                        else None
                    ),
                }
            )
            if len(merged) == max_locations:
                return merged
    return merged
