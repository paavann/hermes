from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import EventScope, EventStatus, ImpactLevel
from hermes_db.models.events.event import Event
from hermes_db.utils.datetime import ensure_utc


class EventValues(TypedDict, total=False):
    """Partial column values accepted by generic Event updates."""

    ai_headline: str
    ai_summary: str | None
    category: str
    category_color: str
    status: EventStatus
    impact_level: ImpactLevel
    scope: EventScope
    location: str | None
    location_name: str | None
    country_code: str | None
    locations: list[dict[str, object]]
    actors: list[dict[str, object]]
    member_hash: str | None
    last_updated_at: datetime


@dataclass(frozen=True, slots=True)
class EventUpdate:
    """Partial update specification for one Event row."""

    event_id: uuid.UUID
    values: EventValues
    bump_version: bool = False


async def update_events(
    session: AsyncSession,
    updates: Sequence[EventUpdate],
) -> None:
    """Apply partial column updates and optional atomic version bumps to Event rows."""
    for item in updates:
        payload: dict[str, object] = dict(item.values)
        updated_at = payload.get("last_updated_at")
        if isinstance(updated_at, datetime):
            payload["last_updated_at"] = ensure_utc(updated_at)
        if not payload and not item.bump_version:
            continue
        stmt = (
            update(Event)
            .where(Event.id == item.event_id)
            .execution_options(synchronize_session=False)
        )
        if payload:
            stmt = stmt.values(payload)
        if item.bump_version:
            stmt = stmt.values(version=Event.version + 1)
        await session.execute(stmt)
