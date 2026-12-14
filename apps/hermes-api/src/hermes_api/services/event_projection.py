from hermes_db.queries.events.read import MapEventRow
from hermes_db.queries.events.relationships import MapRelationshipView
from hermes_api.schemas.events import (
    EventActorItem,
    MapEventResponse,
    MapRelationshipEdgeResponse,
)


_VALID_ACTOR_KINDS = frozenset({"STATE", "ORGANIZATION", "PERSON", "GROUP"})
_VALID_ACTOR_ROLES = frozenset({"ACTOR", "TARGET", "PARTICIPANT"})


def _optional_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def event_actors(raw_actors: object) -> list[EventActorItem]:
    if not isinstance(raw_actors, (list, tuple)):
        return []
    items: list[EventActorItem] = []
    for raw in raw_actors:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        kind = str(raw.get("kind") or "").upper()
        role = str(raw.get("role") or "").upper()
        if (
            not isinstance(name, str)
            or not name.strip()
            or kind not in _VALID_ACTOR_KINDS
            or role not in _VALID_ACTOR_ROLES
        ):
            continue
        loc_name = raw.get("location_name")
        cc = raw.get("country_code")
        items.append(
            EventActorItem(
                name=name.strip(),
                kind=kind,  # type: ignore[arg-type]
                role=role,  # type: ignore[arg-type]
                location_name=(
                    loc_name.strip()
                    if isinstance(loc_name, str) and loc_name.strip()
                    else None
                ),
                country_code=cc.upper() if isinstance(cc, str) and len(cc) == 2 else None,
                latitude=_optional_float(raw.get("latitude")),
                longitude=_optional_float(raw.get("longitude")),
            )
        )
    return items


def map_event_response(
    row: MapEventRow,
    *,
    relationship_count: int = 0,
) -> MapEventResponse:
    event = row.Event
    return MapEventResponse(
        id=event.id,
        ai_headline=event.ai_headline,
        category=event.category,
        category_color=event.category_color,
        location_name=event.location_name,
        country_code=event.country_code,
        latitude=row.latitude,
        longitude=row.longitude,
        importance_score=event.importance_score,
        verification_status=event.verification_status,
        selection_tier=event.selection_tier,
        impact_level=event.impact_level,
        scope=event.scope,
        event_time=event.event_time,
        article_count=event.article_count,
        source_count=event.source_count,
        family_count=event.family_count,
        independent_origin_count=event.independent_origin_count,
        relationship_count=relationship_count,
        actors=event_actors(getattr(event, "actors", None)),
        thread_id=event.thread_id,
        thread_name=row.thread_name,
    )


def relationship_edge_response(
    edge: MapRelationshipView,
) -> MapRelationshipEdgeResponse:
    return MapRelationshipEdgeResponse(
        id=edge.id,
        source_event_id=edge.source_event_id,
        target_event_id=edge.target_event_id,
        source_headline=edge.source_headline,
        source_category=edge.source_category,
        source_category_color=edge.source_category_color,
        source_location_name=edge.source_location_name,
        source_country_code=edge.source_country_code,
        source_latitude=edge.source_latitude,
        source_longitude=edge.source_longitude,
        target_headline=edge.target_headline,
        target_category=edge.target_category,
        target_category_color=edge.target_category_color,
        target_location_name=edge.target_location_name,
        target_country_code=edge.target_country_code,
        target_latitude=edge.target_latitude,
        target_longitude=edge.target_longitude,
        relationship_type=edge.relationship_type,
        confidence=edge.confidence,
        rationale=edge.rationale,
    )
