import asyncio
import gzip
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from hermes_db.enums import (
    EventRelationshipType,
    EventScope,
    ImpactLevel,
    SelectionTier,
    VerificationStatus,
)
from hermes_db.services.event_relationship import MapRelationshipView
from hermes_api.schemas.events import MapSnapshotResponse
from hermes_api.services import map_snapshot as snapshot_module
from hermes_api.services.map_snapshot import MapSnapshotCache, MapSnapshotService


def _event(event_id: uuid.UUID) -> MagicMock:
    event = MagicMock()
    event.id = event_id
    event.ai_headline = "Headline"
    event.category = "POLITICS"
    event.category_color = "#3b82f6"
    event.location_name = "Berlin"
    event.importance_score = 62.5
    event.verification_status = VerificationStatus.CORROBORATED
    event.selection_tier = SelectionTier.PRIMARY
    event.impact_level = ImpactLevel.MODERATE
    event.scope = EventScope.CITY
    event.event_time = None
    event.article_count = 2
    event.source_count = 2
    event.family_count = 1
    event.independent_origin_count = 2
    event.thread_id = None
    return event


def _row(event: MagicMock, *, latitude: float, longitude: float) -> SimpleNamespace:
    return SimpleNamespace(
        Event=event,
        latitude=latitude,
        longitude=longitude,
        thread_name=None,
    )


def _edge(source_id: uuid.UUID, target_id: uuid.UUID) -> MapRelationshipView:
    return MapRelationshipView(
        id=uuid.uuid4(),
        source_event_id=source_id,
        target_event_id=target_id,
        source_headline="Source headline",
        source_category="POLITICS",
        source_category_color="#3b82f6",
        source_location_name="Berlin",
        source_latitude=52.52,
        source_longitude=13.4,
        target_headline="Target headline",
        target_category="CONFLICT",
        target_category_color="#ef4444",
        target_location_name="Kyiv",
        target_latitude=50.45,
        target_longitude=30.52,
        relationship_type=EventRelationshipType.REACTION,
        confidence=0.91,
        rationale="Shared actors across events.",
    )


class FakeEventService:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.limits: list[int] = []

    async def get_map_events(self, limit: int) -> list[SimpleNamespace]:
        self.limits.append(limit)
        return self.rows


class FakeRelationshipService:
    def __init__(self, edges: list[MapRelationshipView]) -> None:
        self.edges = edges
        self.calls: list[tuple[list[uuid.UUID], int, bool]] = []

    async def relationships_for_event_ids(
        self,
        event_ids: list[uuid.UUID],
        *,
        limit: int = 400,
        require_both: bool = False,
    ) -> list[MapRelationshipView]:
        self.calls.append((list(event_ids), limit, require_both))
        return self.edges


class FakeBuilder:
    def __init__(self) -> None:
        self.calls = 0

    async def build(self) -> MapSnapshotResponse:
        self.calls += 1
        return MapSnapshotResponse(
            version=str(self.calls),
            generated_at=datetime.now(UTC),
            events=[],
            relationships=[],
            truncated=False,
        )


def test_build_truncates_payload_at_configured_caps(monkeypatch) -> None:
    monkeypatch.setattr(snapshot_module, "SNAPSHOT_EVENT_LIMIT", 1)
    monkeypatch.setattr(snapshot_module, "SNAPSHOT_RELATIONSHIP_LIMIT", 1)
    event_ids = [uuid.uuid4(), uuid.uuid4()]
    rows = [
        _row(_event(event_ids[0]), latitude=52.52, longitude=13.4),
        _row(_event(event_ids[1]), latitude=50.45, longitude=30.52),
    ]
    edges = [_edge(event_ids[0], event_ids[1]), _edge(event_ids[1], event_ids[0])]
    event_service = FakeEventService(rows)
    relationship_service = FakeRelationshipService(edges)
    service = MapSnapshotService(event_service, relationship_service)

    snapshot = asyncio.run(service.build())

    assert snapshot.truncated is True
    assert [event.id for event in snapshot.events] == [event_ids[0]]
    assert len(snapshot.relationships) == 1
    assert event_service.limits == [2]
    assert relationship_service.calls == [([event_ids[0]], 2, True)]


def test_build_derives_relationship_counts_from_returned_edges() -> None:
    event_ids = [uuid.uuid4(), uuid.uuid4()]
    rows = [
        _row(_event(event_ids[0]), latitude=52.52, longitude=13.4),
        _row(_event(event_ids[1]), latitude=50.45, longitude=30.52),
    ]
    edges = [_edge(event_ids[0], event_ids[1])]
    service = MapSnapshotService(
        FakeEventService(rows),
        FakeRelationshipService(edges),
    )

    snapshot = asyncio.run(service.build())

    assert snapshot.truncated is False
    assert [event.relationship_count for event in snapshot.events] == [1, 1]
    assert len(snapshot.relationships) == 1
    assert len(snapshot.version) == 16


def test_cache_reuses_payload_until_cleared() -> None:
    cache = MapSnapshotCache(ttl_seconds=60.0)
    builder = FakeBuilder()

    first = asyncio.run(cache.get_or_build(builder))
    second = asyncio.run(cache.get_or_build(builder))

    assert builder.calls == 1
    assert first is second
    assert first.etag == 'W/"1"'
    assert gzip.decompress(first.gzipped) == first.body

    cache.clear()

    asyncio.run(cache.get_or_build(builder))
    assert builder.calls == 2


def test_cache_rebuilds_after_expiry() -> None:
    cache = MapSnapshotCache(ttl_seconds=-1.0)
    builder = FakeBuilder()

    asyncio.run(cache.get_or_build(builder))
    asyncio.run(cache.get_or_build(builder))

    assert builder.calls == 2
