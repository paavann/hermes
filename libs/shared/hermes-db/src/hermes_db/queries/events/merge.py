from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from geoalchemy2.functions import ST_X, ST_Y
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    Select,
    String,
    Uuid,
    and_,
    column,
    delete,
    func,
    or_,
    select,
    true,
    update,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import (
    EventScope,
    EventStatus,
    EventTlStatus,
    ImpactLevel,
    SelectionTier,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.events.event_relationship import EventRelationship
from hermes_db.models.events.event_tl import EventTl
from hermes_db.queries.events.membership import (
    EventAggregate,
    recompute,
    recompute_many,
)
from hermes_db.utils.datetime import ensure_utc


class EventPairState(BaseModel):
    """Lightweight event state used for duplicate reconciliation and consolidation."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None = None
    category: str
    event_time: datetime | None = None
    latest_published_at: datetime | None = None
    first_reported_at: datetime
    country_code: str | None = None
    location_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    embedding_model: str | None = None
    member_hash: str | None = None
    article_count: int
    thread_id: uuid.UUID | None = None
    status: EventStatus
    scope: EventScope = EventScope.COUNTRY
    impact_level: ImpactLevel = ImpactLevel.MODERATE
    selection_tier: SelectionTier = SelectionTier.PRIMARY
    actors: tuple[dict[str, object], ...] = ()

    @field_validator(
        "event_time",
        "latest_published_at",
        "first_reported_at",
        mode="after",
    )
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("actors", mode="before")
    @classmethod
    def _coerce_actors(cls, value: object) -> object:
        if not isinstance(value, (list, tuple)):
            return ()
        return tuple(dict(actor) for actor in value if isinstance(actor, dict))


def _state_select() -> Select[tuple[object, ...]]:
    return select(
        Event.id,
        Event.ai_headline,
        Event.ai_summary,
        Event.category,
        Event.event_time,
        Event.latest_published_at,
        Event.first_reported_at,
        Event.country_code,
        Event.location_name,
        ST_Y(Event.location).label("latitude"),
        ST_X(Event.location).label("longitude"),
        Event.embedding_model,
        Event.member_hash,
        Event.article_count,
        Event.thread_id,
        Event.status,
        Event.scope,
        Event.impact_level,
        Event.selection_tier,
        Event.actors,
    )


def _states_from_rows(rows: Sequence[object]) -> list[EventPairState]:
    return [EventPairState.model_validate(row) for row in rows]


async def resolve_event_id(session: AsyncSession, event_id: uuid.UUID) -> uuid.UUID:
    """Follow merge redirects to the canonical surviving event ID."""
    current = event_id
    seen: set[uuid.UUID] = set()
    while current not in seen:
        seen.add(current)
        target = await session.scalar(
            select(Event.merged_into_id).where(Event.id == current)
        )
        if target is None:
            return current
        current = target
    return current


async def recent_states(
    session: AsyncSession,
    *,
    since: datetime,
    limit: int = 200,
) -> list[EventPairState]:
    stmt = (
        _state_select()
        .where(Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
        .where(Event.merged_into_id.is_(None))
        .where(Event.last_updated_at >= since)
        .order_by(Event.importance_score.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return _states_from_rows(rows)


async def thread_states(
    session: AsyncSession,
    *,
    since: datetime,
    thread_limit: int = 100,
) -> dict[uuid.UUID, list[EventPairState]]:
    """Load recent threads grouped for consolidation.

    Threads qualify when at least two events were touched since ``since``.
    Their full active/stale event history is returned so a recent event can
    be consolidated with an older preview or first report of the same
    occurrence.
    """
    thread_stmt = (
        select(Event.thread_id)
        .where(Event.thread_id.is_not(None))
        .where(Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
        .where(Event.merged_into_id.is_(None))
        .where(Event.last_updated_at >= since)
        .group_by(Event.thread_id)
        .having(func.count(Event.id) >= 2)
        .order_by(func.max(Event.importance_score).desc())
        .limit(thread_limit)
    )
    thread_ids = [
        thread_id
        for thread_id in (await session.scalars(thread_stmt)).all()
        if thread_id is not None
    ]
    if not thread_ids:
        return {}

    stmt = (
        _state_select()
        .where(Event.thread_id.in_(thread_ids))
        .where(Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
        .where(Event.merged_into_id.is_(None))
        .order_by(
            Event.thread_id,
            func.coalesce(
                Event.event_time,
                Event.latest_published_at,
                Event.first_reported_at,
            ),
            Event.id,
        )
    )
    rows = (await session.execute(stmt)).all()
    grouped: dict[uuid.UUID, list[EventPairState]] = {
        thread_id: [] for thread_id in thread_ids
    }
    for state in _states_from_rows(rows):
        if state.thread_id is not None:
            grouped[state.thread_id].append(state)
    return {thread_id: events for thread_id, events in grouped.items() if events}


async def family_sets(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, frozenset[uuid.UUID]]:
    """Load each event's current syndication family ids."""
    if not event_ids:
        return {}
    stmt = (
        select(EventMember.event_id, Article.family_id)
        .join(Article, Article.id == EventMember.article_id)
        .where(EventMember.event_id.in_(event_ids))
        .where(EventMember.is_current.is_(True))
        .where(Article.family_id.is_not(None))
    )
    grouped: dict[uuid.UUID, set[uuid.UUID]] = {
        event_id: set() for event_id in event_ids
    }
    for event_id, family_id in (await session.execute(stmt)).all():
        grouped[event_id].add(family_id)
    return {event_id: frozenset(families) for event_id, families in grouped.items()}


async def candidate_entities(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, set[str]]:
    """Collect normalized entity names across each event's current members."""
    grouped: dict[uuid.UUID, set[str]] = {event_id: set() for event_id in event_ids}
    if not event_ids:
        return grouped
    latest_label = (
        select(ArticleLabel.entities)
        .where(ArticleLabel.article_id == EventMember.article_id)
        .order_by(ArticleLabel.created_at.desc())
        .limit(1)
        .correlate(EventMember)
        .lateral("latest_label")
    )
    stmt = (
        select(EventMember.event_id, latest_label.c.entities)
        .select_from(EventMember)
        .join(latest_label, true())
        .where(EventMember.event_id.in_(event_ids))
        .where(EventMember.is_current.is_(True))
    )
    for row in (await session.execute(stmt)).all():
        raw_entities = row.entities
        if not isinstance(raw_entities, (list, tuple)):
            continue
        target = grouped.setdefault(row.event_id, set())
        for entity in raw_entities:
            if not isinstance(entity, dict):
                continue
            name = entity.get("name")
            if isinstance(name, str) and name.strip():
                target.add(name.strip().casefold())
    return grouped


async def member_pair_inputs(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> tuple[dict[uuid.UUID, frozenset[uuid.UUID]], dict[uuid.UUID, set[str]]]:
    """Load syndication families and normalized label entities in one query."""
    families: dict[uuid.UUID, set[uuid.UUID]] = {
        event_id: set() for event_id in event_ids
    }
    entities: dict[uuid.UUID, set[str]] = {event_id: set() for event_id in event_ids}
    if not event_ids:
        return {}, entities

    latest_label = (
        select(ArticleLabel.entities)
        .where(ArticleLabel.article_id == EventMember.article_id)
        .order_by(ArticleLabel.created_at.desc())
        .limit(1)
        .correlate(EventMember)
        .lateral("latest_label")
    )
    stmt = (
        select(
            EventMember.event_id,
            Article.family_id,
            latest_label.c.entities,
        )
        .select_from(EventMember)
        .join(Article, Article.id == EventMember.article_id)
        .outerjoin(latest_label, true())
        .where(EventMember.event_id.in_(event_ids))
        .where(EventMember.is_current.is_(True))
    )
    for row in (await session.execute(stmt)).all():
        if row.family_id is not None:
            families.setdefault(row.event_id, set()).add(row.family_id)
        raw_entities = row.entities
        if not isinstance(raw_entities, (list, tuple)):
            continue
        target = entities.setdefault(row.event_id, set())
        for entity in raw_entities:
            if not isinstance(entity, dict):
                continue
            name = entity.get("name")
            if isinstance(name, str) and name.strip():
                target.add(name.strip().casefold())
    return (
        {event_id: frozenset(values) for event_id, values in families.items()},
        entities,
    )


async def _repoint_relationships(
    session: AsyncSession,
    *,
    survivor_id: uuid.UUID,
    loser_id: uuid.UUID,
) -> None:
    await session.execute(
        delete(EventRelationship).where(
            or_(
                and_(
                    EventRelationship.source_event_id == survivor_id,
                    EventRelationship.target_event_id == loser_id,
                ),
                and_(
                    EventRelationship.source_event_id == loser_id,
                    EventRelationship.target_event_id == survivor_id,
                ),
            )
        )
    )
    stmt = select(EventRelationship).where(
        or_(
            EventRelationship.source_event_id == survivor_id,
            EventRelationship.target_event_id == survivor_id,
            EventRelationship.source_event_id == loser_id,
            EventRelationship.target_event_id == loser_id,
        )
    )
    edges = list((await session.execute(stmt)).scalars().all())
    survivor_neighbors: set[uuid.UUID] = set()
    loser_edges: list[EventRelationship] = []
    for edge in edges:
        if edge.source_event_id == survivor_id:
            survivor_neighbors.add(edge.target_event_id)
        elif edge.target_event_id == survivor_id:
            survivor_neighbors.add(edge.source_event_id)
        else:
            loser_edges.append(edge)

    duplicate_ids: list[uuid.UUID] = []
    for edge in loser_edges:
        other_id = (
            edge.target_event_id
            if edge.source_event_id == loser_id
            else edge.source_event_id
        )
        if other_id == survivor_id or other_id in survivor_neighbors:
            duplicate_ids.append(edge.id)
            continue
        survivor_neighbors.add(other_id)
        if edge.source_event_id == loser_id:
            edge.source_event_id = survivor_id
        else:
            edge.target_event_id = survivor_id
    if duplicate_ids:
        await session.execute(
            delete(EventRelationship).where(EventRelationship.id.in_(duplicate_ids))
        )


async def merge(
    session: AsyncSession,
    *,
    survivor_id: uuid.UUID,
    loser_id: uuid.UUID,
    reason: str,
    now: datetime | None = None,
) -> bool:
    """Move loser members to survivor and redirect the loser.

    Returns False when the merge is already in effect, which makes the
    reconcile stage safe to retry.
    """
    if survivor_id == loser_id:
        return False
    moment = now or datetime.now(UTC)
    survivor_id = await resolve_event_id(session, survivor_id)
    loser_id = await resolve_event_id(session, loser_id)
    if survivor_id == loser_id:
        return False

    loser = await session.get(Event, loser_id)
    survivor = await session.get(Event, survivor_id)
    if loser is None or survivor is None:
        return False
    if loser.merged_into_id == survivor_id:
        return False
    if loser.status == EventStatus.MERGED:
        return False

    await session.execute(
        update(EventMember)
        .where(EventMember.event_id == loser_id)
        .where(EventMember.is_current.is_(True))
        .values(event_id=survivor_id)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(Article)
        .where(Article.event_id == loser_id)
        .values(event_id=survivor_id)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(EventTl)
        .where(EventTl.event_id == loser_id)
        .values(
            status=EventTlStatus.FAILED,
            nodes=[],
            edges=[],
            tl_summary="",
            event_version=None,
            generated_at=moment,
        )
        .execution_options(synchronize_session=False)
    )
    await _repoint_relationships(
        session,
        survivor_id=survivor_id,
        loser_id=loser_id,
    )

    if survivor.thread_id is None and loser.thread_id is not None:
        survivor.thread_id = loser.thread_id

    loser.status = EventStatus.MERGED
    loser.merged_into_id = survivor_id
    loser.merged_at = moment
    loser.merge_reason = reason[:500]
    loser.thread_id = None
    loser.version += 1

    await session.flush()
    await recompute(session, loser_id)
    aggregate = await recompute(session, survivor_id)
    # The member set changed, so the description is stale. Clearing the
    # hash makes the next describe run rebuild it.
    survivor.member_hash = None
    survivor.latest_published_at = aggregate.latest_published_at
    survivor.version += 1
    survivor.last_updated_at = moment
    return True


@dataclass(frozen=True, slots=True)
class MergeRedirect:
    """Single duplicate redirect from loser event into canonical survivor."""

    loser_id: uuid.UUID
    survivor_id: uuid.UUID
    reason: str


def _collapse_redirects(redirects: Sequence[MergeRedirect]) -> list[MergeRedirect]:
    """Compress transitive redirect hops so every survivor is a root target."""
    raw_target = {item.loser_id: item.survivor_id for item in redirects}
    resolved: dict[uuid.UUID, MergeRedirect] = {}
    for item in redirects:
        target = item.survivor_id
        seen = {item.loser_id}
        while target in raw_target and target not in seen:
            seen.add(target)
            target = raw_target[target]
        if target != item.loser_id:
            resolved[item.loser_id] = MergeRedirect(
                loser_id=item.loser_id,
                survivor_id=target,
                reason=item.reason,
            )
    return list(resolved.values())


async def _repoint_many_relationships(
    session: AsyncSession,
    loser_to_survivor: Mapping[uuid.UUID, uuid.UUID],
    affected_ids: Sequence[uuid.UUID],
) -> None:
    """Bulk-repoint relationship edges for merged losers without violating uniqueness."""
    stmt = select(EventRelationship).where(
        or_(
            EventRelationship.source_event_id.in_(affected_ids),
            EventRelationship.target_event_id.in_(affected_ids),
        )
    )
    edges = list((await session.execute(stmt)).scalars().all())
    if not edges:
        return

    # Keep pre-existing survivor edges ahead of moved loser edges on collision.
    edges.sort(
        key=lambda edge: (
            edge.source_event_id in loser_to_survivor
            or edge.target_event_id in loser_to_survivor,
            edge.id,
        )
    )
    seen_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    delete_ids: list[uuid.UUID] = []
    repoint_rows: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]] = []

    for edge in edges:
        new_src = loser_to_survivor.get(edge.source_event_id, edge.source_event_id)
        new_tgt = loser_to_survivor.get(edge.target_event_id, edge.target_event_id)
        if new_src == new_tgt:
            delete_ids.append(edge.id)
            continue
        pair_key = (new_src, new_tgt) if new_src < new_tgt else (new_tgt, new_src)
        if pair_key in seen_pairs:
            delete_ids.append(edge.id)
            continue
        seen_pairs.add(pair_key)
        if (new_src, new_tgt) != (edge.source_event_id, edge.target_event_id):
            repoint_rows.append((edge.id, new_src, new_tgt))

    if delete_ids:
        await session.execute(
            delete(EventRelationship).where(EventRelationship.id.in_(delete_ids))
        )
    if repoint_rows:
        repoint_values = values(
            column("id", Uuid),
            column("source_event_id", Uuid),
            column("target_event_id", Uuid),
            name="repoint_relationships",
        ).data(repoint_rows)
        await session.execute(
            update(EventRelationship)
            .where(EventRelationship.id == repoint_values.c.id)
            .values(
                source_event_id=repoint_values.c.source_event_id,
                target_event_id=repoint_values.c.target_event_id,
            )
            .execution_options(synchronize_session=False)
        )


async def apply_merges(
    session: AsyncSession,
    redirects: Sequence[MergeRedirect],
    *,
    inherited_threads: Mapping[uuid.UUID, uuid.UUID] | None = None,
    now: datetime | None = None,
) -> dict[uuid.UUID, EventAggregate]:
    """Merge a batch of loser events into canonical survivors in set-based queries."""
    resolved = _collapse_redirects(redirects)
    if not resolved:
        return {}

    moment = ensure_utc(now) if now is not None else datetime.now(UTC)
    loser_values = values(
        column("loser_id", Uuid),
        column("survivor_id", Uuid),
        column("reason", String),
        name="merge_losers",
    ).data(
        [(item.loser_id, item.survivor_id, item.reason[:500]) for item in resolved]
    )
    retired_stmt = (
        update(Event)
        .where(Event.id == loser_values.c.loser_id)
        .where(Event.merged_into_id.is_(None))
        .where(Event.status != EventStatus.MERGED)
        .values(
            status=EventStatus.MERGED,
            merged_into_id=loser_values.c.survivor_id,
            merged_at=moment,
            merge_reason=loser_values.c.reason,
            thread_id=None,
            article_count=0,
            source_count=0,
            family_count=0,
            independent_origin_count=0,
            embedding=None,
            embedding_model=None,
            version=Event.version + 1,
        )
        .returning(Event.id)
        .execution_options(synchronize_session=False)
    )
    retired_ids = set((await session.execute(retired_stmt)).scalars().all())
    active_redirects = [item for item in resolved if item.loser_id in retired_ids]
    if not active_redirects:
        return {}

    redirect_rows = [(item.loser_id, item.survivor_id) for item in active_redirects]
    redirect_values = values(
        column("loser_id", Uuid),
        column("survivor_id", Uuid),
        name="merge_redirects",
    ).data(redirect_rows)

    await session.execute(
        update(EventMember)
        .where(EventMember.event_id == redirect_values.c.loser_id)
        .where(EventMember.is_current.is_(True))
        .values(event_id=redirect_values.c.survivor_id)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(Article)
        .where(Article.event_id == redirect_values.c.loser_id)
        .values(event_id=redirect_values.c.survivor_id)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(EventTl)
        .where(EventTl.event_id.in_(retired_ids))
        .values(
            status=EventTlStatus.FAILED,
            nodes=[],
            edges=[],
            tl_summary="",
            event_version=None,
            generated_at=moment,
        )
        .execution_options(synchronize_session=False)
    )

    loser_to_survivor = {item.loser_id: item.survivor_id for item in active_redirects}
    survivor_ids = list(dict.fromkeys(item.survivor_id for item in active_redirects))
    await _repoint_many_relationships(
        session,
        loser_to_survivor,
        [*retired_ids, *survivor_ids],
    )

    aggregates = await recompute_many(session, survivor_ids, now=moment)

    thread_lookup = inherited_threads or {}
    if any(thread_lookup.get(sid) is not None for sid in survivor_ids):
        survivor_values = values(
            column("id", Uuid),
            column("thread_id", Uuid),
            name="merge_survivors",
        ).data([(sid, thread_lookup.get(sid)) for sid in survivor_ids])
        await session.execute(
            update(Event)
            .where(Event.id == survivor_values.c.id)
            .values(
                member_hash=None,
                thread_id=func.coalesce(Event.thread_id, survivor_values.c.thread_id),
                last_updated_at=moment,
                version=Event.version + 1,
            )
            .execution_options(synchronize_session=False)
        )
    else:
        await session.execute(
            update(Event)
            .where(Event.id.in_(survivor_ids))
            .values(
                member_hash=None,
                last_updated_at=moment,
                version=Event.version + 1,
            )
            .execution_options(synchronize_session=False)
        )
    return aggregates
