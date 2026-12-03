import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from hermes_db.enums import EventScope, EventStatus
from hermes_db.models.event import Event
from hermes_db.services.event import EventService
from hermes_db.services.event_relationship import (
    EventRelationshipService,
    EventRelationshipView,
)
from hermes_db.session import get_db
from sqlalchemy.ext.asyncio import AsyncSession
from hermes_api.schemas.events import (
    ArticleResponse,
    EventDetailResponse,
    EventRelationshipItem,
    EventResponse,
    MapEventResponse,
    MapRelationshipEdgeResponse,
    MapSnapshotResponse,
)
from hermes_api.services.event_projection import (
    event_actors,
    map_event_response,
    relationship_edge_response,
)
from hermes_api.services.map_snapshot import MapSnapshotService, map_snapshot_cache


router = APIRouter()


async def get_event_service(db: AsyncSession = Depends(get_db)) -> EventService:
    return EventService(db)


async def get_relationship_service(
    db: AsyncSession = Depends(get_db),
) -> EventRelationshipService:
    return EventRelationshipService(db)


async def get_map_snapshot_service(
    event_service: EventService = Depends(get_event_service),
    relationship_service: EventRelationshipService = Depends(
        get_relationship_service
    ),
) -> MapSnapshotService:
    return MapSnapshotService(event_service, relationship_service)


def _opaque_etag(value: str) -> str:
    return value.removeprefix("W/")


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = _opaque_etag(etag)
    candidates = {
        _opaque_etag(value.strip()) for value in header.split(",") if value.strip()
    }
    return "*" in candidates or target in candidates


def _event_response(
    event: Event, *, relationship_count: int = 0
) -> EventResponse:
    thread_name = event.thread.name if event.thread is not None else None
    return EventResponse(
        id=event.id,
        ai_headline=event.ai_headline,
        category=event.category,
        category_color=event.category_color,
        location_name=event.location_name,
        importance_score=event.importance_score,
        score_breakdown=event.score_breakdown,
        verification_status=event.verification_status,
        selection_tier=event.selection_tier,
        impact_level=event.impact_level,
        scope=event.scope,
        article_count=event.article_count,
        source_count=event.source_count,
        family_count=event.family_count,
        independent_origin_count=event.independent_origin_count,
        relationship_count=relationship_count,
        actors=event_actors(getattr(event, "actors", None)),
        thread_id=event.thread_id,
        thread_name=thread_name,
        status=event.status,
        event_time=event.event_time,
        first_reported_at=event.first_reported_at,
        last_updated_at=event.last_updated_at,
    )


def _relationship_item(rel: EventRelationshipView) -> EventRelationshipItem:
    return EventRelationshipItem(
        id=rel.id,
        relationship_type=rel.relationship_type,
        direction=rel.direction,
        confidence=rel.confidence,
        rationale=rel.rationale,
        related_event_id=rel.related_event_id,
        related_headline=rel.related_headline,
        related_category=rel.related_category,
        related_category_color=rel.related_category_color,
        related_location_name=rel.related_location_name,
        related_latitude=rel.related_latitude,
        related_longitude=rel.related_longitude,
        related_importance_score=rel.related_importance_score,
        related_event_time=rel.related_event_time,
    )


@router.get("/", response_model=list[EventResponse])
async def get_events(
    status: EventStatus | None = Query(
        EventStatus.ACTIVE, description="filter events by status."
    ),
    scope: EventScope | None = Query(None, description="filter by event scope."),
    limit: int = Query(
        50, ge=1, le=200, description="maximum number of events to return."
    ),
    event_service: EventService = Depends(get_event_service),
) -> list[EventResponse]:
    events = await event_service.get_events(status=status, scope=scope, limit=limit)
    counts = await event_service.relationship_counts([event.id for event in events])
    return [
        _event_response(event, relationship_count=counts.get(event.id, 0))
        for event in events
    ]


@router.get("/bbox", response_model=list[MapEventResponse])
async def get_events_by_bbox(
    north: float = Query(..., ge=-90, le=90, description="northern latitude boundary."),
    south: float = Query(..., ge=-90, le=90, description="southern latitude boundary."),
    east: float = Query(
        ..., ge=-180, le=180, description="eastern longitude boundary."
    ),
    west: float = Query(
        ..., ge=-180, le=180, description="western longitude boundary."
    ),
    event_service: EventService = Depends(get_event_service),
) -> list[MapEventResponse]:
    rows = await event_service.get_events_by_bbox(
        north=north, south=south, east=east, west=west
    )
    counts = await event_service.relationship_counts([row.Event.id for row in rows])
    return [
        map_event_response(row, relationship_count=counts.get(row.Event.id, 0))
        for row in rows
    ]


@router.get("/relationships", response_model=list[MapRelationshipEdgeResponse])
async def get_relationships_by_bbox(
    north: float = Query(..., ge=-90, le=90, description="northern latitude boundary."),
    south: float = Query(..., ge=-90, le=90, description="southern latitude boundary."),
    east: float = Query(
        ..., ge=-180, le=180, description="eastern longitude boundary."
    ),
    west: float = Query(
        ..., ge=-180, le=180, description="western longitude boundary."
    ),
    limit: int = Query(
        400, ge=1, le=1000, description="maximum number of relationship edges to return."
    ),
    event_service: EventService = Depends(get_event_service),
    relationship_service: EventRelationshipService = Depends(
        get_relationship_service
    ),
) -> list[MapRelationshipEdgeResponse]:
    rows = await event_service.get_events_by_bbox(
        north=north, south=south, east=east, west=west
    )
    event_ids = [row.Event.id for row in rows]
    if not event_ids:
        return []
    edges = await relationship_service.relationships_for_event_ids(
        event_ids,
        limit=limit,
    )
    return [relationship_edge_response(edge) for edge in edges]


@router.get(
    "/snapshot",
    response_model=MapSnapshotResponse,
    responses={304: {"description": "map snapshot is unchanged."}},
)
async def get_map_snapshot(
    request: Request,
    snapshot_service: MapSnapshotService = Depends(get_map_snapshot_service),
) -> Response:
    payload = await map_snapshot_cache.get_or_build(snapshot_service)
    headers = {
        "Cache-Control": "public, max-age=300, stale-while-revalidate=3600",
        "ETag": payload.etag,
        "Vary": "Accept-Encoding",
    }
    if _etag_matches(request.headers.get("if-none-match"), payload.etag):
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", ""):
        headers["Content-Encoding"] = "gzip"
        return Response(
            content=payload.gzipped,
            media_type="application/json",
            headers=headers,
        )
    return Response(
        content=payload.body,
        media_type="application/json",
        headers=headers,
    )


@router.get("/{event_id}", response_model=EventDetailResponse)
async def get_event(
    event_id: uuid.UUID,
    event_service: EventService = Depends(get_event_service),
    relationship_service: EventRelationshipService = Depends(
        get_relationship_service
    ),
) -> EventDetailResponse:
    event = await event_service.get_event_by_id(event_id)
    if not event:
        raise HTTPException(status_code=404, detail="event not found.")
    relationships = await relationship_service.relationships_for_event(event.id)
    relationship_items = [_relationship_item(rel) for rel in relationships]
    base = _event_response(event, relationship_count=len(relationship_items))
    articles = [
        ArticleResponse(
            id=article.id,
            title=article.title,
            url=article.url,
            published_at=article.published_at,
            source_name=article.source.name if article.source is not None else None,
        )
        for article in sorted(
            event.articles,
            key=lambda item: item.published_at or event.first_reported_at,
            reverse=True,
        )[:50]
    ]
    return EventDetailResponse(
        **base.model_dump(),
        ai_summary=event.ai_summary or "",
        articles=articles,
        relationships=relationship_items,
    )
