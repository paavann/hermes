from __future__ import annotations
import asyncio
import gzip
import hashlib
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from hermes_db.services.event import EventService
from hermes_db.services.event_relationship import EventRelationshipService
from hermes_api.schemas.events import (
    MapEventResponse,
    MapRelationshipEdgeResponse,
    MapSnapshotResponse,
)
from hermes_api.services.event_projection import (
    map_event_response,
    relationship_edge_response,
)


SNAPSHOT_EVENT_LIMIT = 5000
SNAPSHOT_RELATIONSHIP_LIMIT = 10000
SNAPSHOT_CACHE_TTL_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class SnapshotPayload:
    etag: str
    body: bytes
    gzipped: bytes


class MapSnapshotBuilder(Protocol):
    async def build(self) -> MapSnapshotResponse: ...


def _data_version(
    events: Sequence[MapEventResponse],
    relationships: Sequence[MapRelationshipEdgeResponse],
) -> str:
    digest = hashlib.sha256()
    for event in events:
        digest.update(event.model_dump_json().encode("utf-8"))
    for relationship in relationships:
        digest.update(relationship.model_dump_json().encode("utf-8"))
    return digest.hexdigest()[:16]


class MapSnapshotService:
    def __init__(
        self,
        event_service: EventService,
        relationship_service: EventRelationshipService,
    ) -> None:
        self._event_service = event_service
        self._relationship_service = relationship_service

    async def build(self) -> MapSnapshotResponse:
        rows = list(
            await self._event_service.get_map_events(limit=SNAPSHOT_EVENT_LIMIT + 1)
        )
        events_truncated = len(rows) > SNAPSHOT_EVENT_LIMIT
        rows = rows[:SNAPSHOT_EVENT_LIMIT]
        event_ids = [row.Event.id for row in rows]
        edges = (
            await self._relationship_service.relationships_for_event_ids(
                event_ids,
                limit=SNAPSHOT_RELATIONSHIP_LIMIT + 1,
                require_both=True,
            )
            if event_ids
            else []
        )
        relationships_truncated = len(edges) > SNAPSHOT_RELATIONSHIP_LIMIT
        edges = edges[:SNAPSHOT_RELATIONSHIP_LIMIT]
        counts: dict[uuid.UUID, int] = {}
        for edge in edges:
            counts[edge.source_event_id] = counts.get(edge.source_event_id, 0) + 1
            counts[edge.target_event_id] = counts.get(edge.target_event_id, 0) + 1
        events = [
            map_event_response(row, relationship_count=counts.get(row.Event.id, 0))
            for row in rows
        ]
        relationships = [relationship_edge_response(edge) for edge in edges]
        return MapSnapshotResponse(
            version=_data_version(events, relationships),
            generated_at=datetime.now(UTC),
            events=events,
            relationships=relationships,
            truncated=events_truncated or relationships_truncated,
        )


class MapSnapshotCache:
    def __init__(self, ttl_seconds: float) -> None:
        self._ttl_seconds = ttl_seconds
        self._payload: SnapshotPayload | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    def clear(self) -> None:
        self._payload = None
        self._expires_at = 0.0

    async def get_or_build(self, builder: MapSnapshotBuilder) -> SnapshotPayload:
        now = time.monotonic()
        cached = self._payload
        if cached is not None and now < self._expires_at:
            return cached
        async with self._lock:
            now = time.monotonic()
            cached = self._payload
            if cached is not None and now < self._expires_at:
                return cached
            snapshot = await builder.build()
            body = snapshot.model_dump_json().encode("utf-8")
            payload = SnapshotPayload(
                etag=f'W/"{snapshot.version}"',
                body=body,
                gzipped=gzip.compress(body, compresslevel=6),
            )
            self._payload = payload
            self._expires_at = now + self._ttl_seconds
            return payload


map_snapshot_cache = MapSnapshotCache(SNAPSHOT_CACHE_TTL_SECONDS)
