"""Shared batch merge pipeline for event reconciliation and relationships."""

from __future__ import annotations
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol
from hermes_db.enums import ImpactLevel, SelectionTier
from hermes_db.queries.events import EventState, MergeRedirect, merge
from hermes_db.services import ThreadService
from sqlalchemy.ext.asyncio import AsyncSession
from hermes_worker.services import event_scoring


class MergeEventState(Protocol):
    """Minimal event fields required to rescore and thread merged survivors."""

    @property
    def impact_level(self) -> ImpactLevel: ...

    @property
    def event_time(self) -> datetime | None: ...

    @property
    def selection_tier(self) -> SelectionTier: ...

    @property
    def thread_id(self) -> uuid.UUID | None: ...


async def apply_event_merges(
    session: AsyncSession,
    redirects: Sequence[MergeRedirect],
    *,
    events: Mapping[uuid.UUID, MergeEventState],
    now: datetime,
) -> list[MergeRedirect]:
    """Apply redirects, rescore survivors, and refresh affected threads."""
    if not redirects:
        return []

    parent = {item.loser_id: item.survivor_id for item in redirects}

    def root_of(event_id: uuid.UUID) -> uuid.UUID:
        seen: set[uuid.UUID] = set()
        while event_id in parent and event_id not in seen:
            seen.add(event_id)
            event_id = parent[event_id]
        return event_id

    roots = [root_of(item.survivor_id) for item in redirects]
    inherited_threads: dict[uuid.UUID, uuid.UUID] = {}
    for item, root_id in zip(redirects, roots, strict=True):
        root = events[root_id]
        loser = events[item.loser_id]
        if (
            root.thread_id is None
            and loser.thread_id is not None
            and root_id not in inherited_threads
        ):
            inherited_threads[root_id] = loser.thread_id

    aggregates = await merge.apply_merges(
        session,
        redirects,
        inherited_threads=inherited_threads,
        now=now,
    )
    if not aggregates:
        return []

    applied_roots = [
        (item, root_id)
        for item, root_id in zip(redirects, roots, strict=True)
        if root_id in aggregates
    ]
    applied = [item for item, _root_id in applied_roots]
    survivor_states: list[EventState] = []
    for survivor_id, aggregate in aggregates.items():
        event = events[survivor_id]
        survivor_states.append(
            EventState(
                id=survivor_id,
                impact_level=event.impact_level,
                verification_status=aggregate.verification_status,
                latest_published_at=aggregate.latest_published_at,
                event_time=event.event_time,
                selection_tier=event.selection_tier,
            )
        )
    if survivor_states:
        await event_scoring.rescore_events(session, survivor_states, now=now)

    affected_threads = {
        thread_id
        for item, root_id in applied_roots
        for thread_id in (
            events[root_id].thread_id,
            events[item.loser_id].thread_id,
        )
        if thread_id is not None
    }
    if affected_threads:
        await ThreadService(session).recompute_many(sorted(affected_threads), now=now)
    return applied
