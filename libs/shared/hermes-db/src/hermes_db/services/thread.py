from __future__ import annotations

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from geoalchemy2.functions import ST_X, ST_Y
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    String,
    Uuid,
    and_,
    cast,
    column,
    func,
    select,
    true,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import (
    EventStatus,
    ImpactLevel,
    ThreadKind,
    ThreadStatus,
    VerificationStatus,
)
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.events.thread import Thread
from hermes_db.utils.datetime import ensure_utc


THREAD_DORMANT_DAYS = 7
THREAD_ENDED_DAYS = 30
THREAD_IMPORTANCE_HALF_LIFE_HOURS = 168.0


def normalize_name(value: str) -> str:
    return " ".join(value.split()).casefold()[:255]


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def _extract_names(raw_items: object) -> list[str]:
    if not isinstance(raw_items, (list, tuple)):
        return []
    names: list[str] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


class ThreadEventSnapshot(BaseModel):
    """Lean unthreaded event snapshot used for thread matching and creation."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None = None
    category: str
    event_time: datetime | None = None
    latest_published_at: datetime | None = None
    first_reported_at: datetime
    importance_score: float
    embedding_model: str | None = None
    entities: frozenset[str] = frozenset()
    locations: tuple[str, ...] = ()

    @field_validator(
        "event_time",
        "latest_published_at",
        "first_reported_at",
        mode="after",
    )
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None


class ThreadCandidate(BaseModel):
    """Candidate story thread metadata without heavy vector columns."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: uuid.UUID
    name: str
    description: str | None = None
    kind: ThreadKind
    status: ThreadStatus
    last_event_at: datetime | None = None
    importance: float
    event_count: int
    embedding_model: str | None = None
    entities: frozenset[str] = frozenset()

    @field_validator("last_event_at", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("entities", mode="before")
    @classmethod
    def _coerce_entities(cls, value: object) -> object:
        if isinstance(value, frozenset):
            return value
        if isinstance(value, (list, tuple)) and (not value or isinstance(value[0], dict)):
            return frozenset(name.casefold() for name in _extract_names(value))
        return value


@dataclass(frozen=True, slots=True)
class ThreadSpec:
    name: str
    kind: ThreadKind = ThreadKind.DEVELOPING
    description: str | None = None
    entities: list[dict[str, object]] | None = None
    keywords: list[str] | None = None
    started_at: datetime | None = None
    embedding: Sequence[float] | None = None
    embedding_model: str | None = None
    last_event_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ThreadMatch:
    candidate: ThreadCandidate
    score: float
    embedding_similarity: float
    entity_similarity: float


@dataclass(frozen=True, slots=True)
class ThreadEventView:
    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None
    category: str
    category_color: str
    impact_level: ImpactLevel
    importance_score: float
    verification_status: VerificationStatus
    location_name: str | None
    latitude: float | None
    longitude: float | None
    first_reported_at: datetime
    last_updated_at: datetime


class ThreadService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _build_thread(self, spec: ThreadSpec) -> Thread:
        return Thread(
            name=spec.name[:255],
            name_norm=normalize_name(spec.name),
            kind=spec.kind,
            description=spec.description,
            entities=spec.entities or [],
            keywords=spec.keywords or [],
            started_at=(
                ensure_utc(spec.started_at) if spec.started_at is not None else None
            ),
            last_event_at=(
                ensure_utc(spec.last_event_at)
                if spec.last_event_at is not None
                else None
            ),
            embedding=list(spec.embedding) if spec.embedding is not None else None,
            embedding_model=spec.embedding_model,
            event_count=0,
        )

    async def create_thread(
        self,
        name: str,
        *,
        kind: ThreadKind = ThreadKind.DEVELOPING,
        description: str | None = None,
        entities: list[dict[str, object]] | None = None,
        keywords: list[str] | None = None,
        started_at: datetime | None = None,
        embedding: Sequence[float] | None = None,
        embedding_model: str | None = None,
        last_event_at: datetime | None = None,
    ) -> Thread:
        thread = self._build_thread(
            ThreadSpec(
                name=name,
                kind=kind,
                description=description,
                entities=entities,
                keywords=keywords,
                started_at=started_at,
                embedding=embedding,
                embedding_model=embedding_model,
                last_event_at=last_event_at,
            )
        )
        self._session.add(thread)
        await self._session.flush()
        return thread

    async def create_threads(self, specs: Sequence[ThreadSpec]) -> list[Thread]:
        if not specs:
            return []
        threads = [self._build_thread(spec) for spec in specs]
        self._session.add_all(threads)
        await self._session.flush()
        return threads

    async def get_thread(self, thread_id: uuid.UUID) -> Thread | None:
        return await self._session.get(Thread, thread_id)

    async def thread_events(
        self,
        thread_id: uuid.UUID,
    ) -> list[ThreadEventView]:
        stmt = (
            select(
                Event.id,
                Event.ai_headline,
                Event.ai_summary,
                Event.category,
                Event.category_color,
                Event.impact_level,
                Event.importance_score,
                Event.verification_status,
                Event.location_name,
                ST_Y(Event.location).label("latitude"),
                ST_X(Event.location).label("longitude"),
                Event.first_reported_at,
                Event.last_updated_at,
            )
            .where(Event.thread_id == thread_id)
            .where(Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
            .where(Event.merged_into_id.is_(None))
            .order_by(Event.first_reported_at)
        )
        rows = (await self._session.execute(stmt)).all()
        return [
            ThreadEventView(
                id=row.id,
                ai_headline=row.ai_headline,
                ai_summary=row.ai_summary,
                category=row.category,
                category_color=row.category_color,
                impact_level=row.impact_level,
                importance_score=row.importance_score,
                verification_status=row.verification_status,
                location_name=row.location_name,
                latitude=float(row.latitude) if row.latitude is not None else None,
                longitude=float(row.longitude) if row.longitude is not None else None,
                first_reported_at=ensure_utc(row.first_reported_at),
                last_updated_at=ensure_utc(row.last_updated_at),
            )
            for row in rows
        ]

    async def list_threads(
        self,
        *,
        statuses: Sequence[ThreadStatus] = (
            ThreadStatus.ACTIVE,
            ThreadStatus.DORMANT,
        ),
        limit: int = 100,
    ) -> list[Thread]:
        stmt = (
            select(Thread)
            .where(Thread.status.in_(list(statuses)))
            .order_by(Thread.importance.desc(), Thread.last_event_at.desc().nullslast())
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def assign_event(
        self,
        event_id: uuid.UUID,
        thread_id: uuid.UUID,
        *,
        now: datetime | None = None,
        recompute: bool = True,
    ) -> bool:
        moment = now or datetime.now(UTC)
        result = await self._session.execute(
            update(Event)
            .where(Event.id == event_id)
            .values(thread_id=thread_id, last_updated_at=moment)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(Thread)
            .where(Thread.id == thread_id)
            .values(
                status=ThreadStatus.ACTIVE,
                last_event_at=moment,
                ended_at=None,
            )
            .execution_options(synchronize_session=False)
        )
        if recompute:
            await self.recompute(thread_id, now=moment)
        return isinstance(result, CursorResult) and bool(result.rowcount)

    async def assign_events(
        self,
        assignments: Sequence[tuple[uuid.UUID, uuid.UUID]],
        *,
        now: datetime | None = None,
    ) -> None:
        """Assign multiple events to threads and recompute each touched thread once."""
        if not assignments:
            return
        moment = ensure_utc(now) if now is not None else datetime.now(UTC)
        deduped = dict(assignments)
        rows = list(deduped.items())
        thread_ids = list(dict.fromkeys(thread_id for _, thread_id in rows))

        assign_values = values(
            column("event_id", Uuid),
            column("thread_id", Uuid),
            name="thread_assignments",
        ).data(rows)
        await self._session.execute(
            update(Event)
            .where(Event.id == assign_values.c.event_id)
            .values(
                thread_id=assign_values.c.thread_id,
                last_updated_at=moment,
            )
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(Thread)
            .where(Thread.id.in_(thread_ids))
            .values(
                status=ThreadStatus.ACTIVE,
                last_event_at=moment,
                ended_at=None,
            )
            .execution_options(synchronize_session=False)
        )
        await self.recompute_many(thread_ids, now=moment)

    async def _thread_member_labels(
        self,
        event_ids: Sequence[uuid.UUID],
    ) -> list[tuple[uuid.UUID, object, object]]:
        if not event_ids:
            return []
        latest_label = (
            select(ArticleLabel.entities, ArticleLabel.fact)
            .where(ArticleLabel.article_id == EventMember.article_id)
            .order_by(ArticleLabel.created_at.desc())
            .limit(1)
            .correlate(EventMember)
            .lateral("latest_label")
        )
        stmt = (
            select(
                EventMember.event_id,
                latest_label.c.entities,
                latest_label.c.fact,
            )
            .select_from(EventMember)
            .join(latest_label, true())
            .where(EventMember.event_id.in_(event_ids))
            .where(EventMember.is_current.is_(True))
        )
        rows = (await self._session.execute(stmt)).all()
        return [(row.event_id, row.entities, row.fact) for row in rows]

    async def recompute_many(
        self,
        thread_ids: Sequence[uuid.UUID],
        *,
        now: datetime | None = None,
    ) -> list[uuid.UUID]:
        unique_ids = list(dict.fromkeys(thread_ids))
        if not unique_ids:
            return []

        moment = ensure_utc(now) if now is not None else datetime.now(UTC)
        thread_rows = (
            await self._session.execute(
                select(Thread.id, Thread.name).where(Thread.id.in_(unique_ids))
            )
        ).all()
        if not thread_rows:
            return []

        found_ids = [row.id for row in thread_rows]
        event_rows = (
            await self._session.execute(
                select(
                    Event.id,
                    Event.thread_id,
                    Event.importance_score,
                    Event.event_time,
                    Event.latest_published_at,
                    Event.first_reported_at,
                )
                .where(Event.thread_id.in_(found_ids))
                .where(Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
                .where(Event.merged_into_id.is_(None))
            )
        ).all()

        events_by_thread: dict[uuid.UUID, list[object]] = {}
        event_to_thread: dict[uuid.UUID, uuid.UUID] = {}
        for row in event_rows:
            if row.thread_id is None:
                continue
            events_by_thread.setdefault(row.thread_id, []).append(row)
            event_to_thread[row.id] = row.thread_id

        label_rows = await self._thread_member_labels(list(event_to_thread))
        labels_by_thread: dict[uuid.UUID, list[tuple[object, object]]] = {}
        for event_id, raw_entities, fact in label_rows:
            tid = event_to_thread.get(event_id)
            if tid is not None:
                labels_by_thread.setdefault(tid, []).append((raw_entities, fact))

        update_rows: list[tuple[object, ...]] = []
        for row in thread_rows:
            t_events = events_by_thread.get(row.id, [])
            timestamps = [
                ensure_utc(ev.latest_published_at)
                if ev.latest_published_at is not None
                else (
                    ensure_utc(ev.event_time)
                    if ev.event_time is not None
                    else ensure_utc(ev.first_reported_at)
                )
                for ev in t_events
            ]
            last_event_at = max(timestamps) if timestamps else None
            age_hours = (
                max(0.0, (moment - last_event_at).total_seconds() / 3600.0)
                if last_event_at is not None
                else 0.0
            )
            max_importance = max((ev.importance_score for ev in t_events), default=0.0)
            importance = round(
                max_importance
                * math.exp(-age_hours / THREAD_IMPORTANCE_HALF_LIFE_HOURS),
                2,
            )
            entity_map: dict[str, str] = {}
            keyword_counts: dict[str, int] = {}
            for raw_entities, fact in labels_by_thread.get(row.id, ()):
                if isinstance(raw_entities, (list, tuple)):
                    for entity in raw_entities:
                        if not isinstance(entity, dict):
                            continue
                        name = entity.get("name")
                        kind = entity.get("kind")
                        if isinstance(name, str) and name.strip():
                            entity_map.setdefault(
                                name.strip(),
                                kind if isinstance(kind, str) else "OTHER",
                            )
                if isinstance(fact, str) and fact:
                    for token in fact.casefold().split():
                        cleaned = token.strip(".,;:!?()[]\"'")
                        if len(cleaned) >= 5:
                            keyword_counts[cleaned] = keyword_counts.get(cleaned, 0) + 1

            top_entities = [
                {"name": name, "kind": kind}
                for name, kind in sorted(entity_map.items())[:12]
            ]
            keywords = [
                token
                for token, _count in sorted(
                    keyword_counts.items(),
                    key=lambda item: (-item[1], item[0]),
                )[:10]
            ]
            update_rows.append(
                (
                    row.id,
                    len(t_events),
                    last_event_at,
                    importance,
                    top_entities,
                    keywords,
                    normalize_name(row.name),
                )
            )

        update_values = values(
            column("thread_id", Uuid),
            column("event_count", Integer),
            column("last_event_at", DateTime(timezone=True)),
            column("importance", Float),
            column("entities", JSONB),
            column("keywords", JSONB),
            column("name_norm", String),
            name="thread_stats",
        ).data(update_rows)

        centroid_sq = (
            select(func.avg(Event.embedding))
            .where(
                Event.thread_id == Thread.id,
                Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]),
                Event.merged_into_id.is_(None),
                Event.embedding.is_not(None),
            )
            .scalar_subquery()
        )
        embedding_model_sq = (
            select(Event.embedding_model)
            .where(
                Event.thread_id == Thread.id,
                Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]),
                Event.merged_into_id.is_(None),
                Event.embedding_model.is_not(None),
            )
            .order_by(Event.first_reported_at, Event.id)
            .limit(1)
            .scalar_subquery()
        )
        await self._session.execute(
            update(Thread)
            .where(Thread.id == update_values.c.thread_id)
            .values(
                event_count=update_values.c.event_count,
                last_event_at=cast(
                    update_values.c.last_event_at,
                    DateTime(timezone=True),
                ),
                importance=update_values.c.importance,
                entities=update_values.c.entities,
                keywords=update_values.c.keywords,
                name_norm=update_values.c.name_norm,
                embedding=centroid_sq,
                embedding_model=embedding_model_sq,
            )
            .execution_options(synchronize_session=False)
        )
        return found_ids

    async def recompute(
        self,
        thread_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> Thread | None:
        updated = await self.recompute_many([thread_id], now=now)
        if not updated:
            return None
        return await self.get_thread(thread_id)

    async def unthreaded_events(
        self,
        *,
        limit: int = 200,
    ) -> list[ThreadEventSnapshot]:
        stmt = (
            select(
                Event.id,
                Event.ai_headline,
                Event.ai_summary,
                Event.category,
                Event.event_time,
                Event.latest_published_at,
                Event.first_reported_at,
                Event.importance_score,
                Event.embedding_model,
            )
            .where(Event.status == EventStatus.ACTIVE)
            .where(Event.merged_into_id.is_(None))
            .where(Event.thread_id.is_(None))
            .order_by(Event.importance_score.desc(), Event.first_reported_at.desc())
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).all()
        if not rows:
            return []

        event_ids = [row.id for row in rows]
        latest_label = (
            select(ArticleLabel.entities, ArticleLabel.locations)
            .where(ArticleLabel.article_id == EventMember.article_id)
            .order_by(ArticleLabel.created_at.desc())
            .limit(1)
            .correlate(EventMember)
            .lateral("latest_label")
        )
        label_stmt = (
            select(
                EventMember.event_id,
                latest_label.c.entities,
                latest_label.c.locations,
            )
            .select_from(EventMember)
            .join(latest_label, true())
            .where(EventMember.event_id.in_(event_ids))
            .where(EventMember.is_current.is_(True))
        )
        label_rows = (await self._session.execute(label_stmt)).all()
        entities_by_event: dict[uuid.UUID, set[str]] = {}
        locations_by_event: dict[uuid.UUID, list[str]] = {}
        for lrow in label_rows:
            names = _extract_names(lrow.entities)
            if names:
                entities_by_event.setdefault(lrow.event_id, set()).update(
                    name.casefold() for name in names
                )
            locs = _extract_names(lrow.locations)
            if locs:
                locations_by_event.setdefault(lrow.event_id, []).extend(locs)

        snapshots: list[ThreadEventSnapshot] = []
        for row in rows:
            base = ThreadEventSnapshot.model_validate(row)
            entities = frozenset(entities_by_event.get(base.id, ()))
            locations = tuple(locations_by_event.get(base.id, ()))
            if entities or locations:
                snapshots.append(
                    base.model_copy(
                        update={"entities": entities, "locations": locations}
                    )
                )
            else:
                snapshots.append(base)
        return snapshots

    async def candidates(
        self,
        event: ThreadEventSnapshot | None = None,
        *,
        limit: int = 40,
    ) -> list[ThreadCandidate]:
        del event
        stmt = (
            select(
                Thread.id,
                Thread.name,
                Thread.description,
                Thread.kind,
                Thread.status,
                Thread.last_event_at,
                Thread.importance,
                Thread.event_count,
                Thread.embedding_model,
                Thread.entities,
            )
            .where(Thread.status.in_([ThreadStatus.ACTIVE, ThreadStatus.DORMANT]))
            .order_by(Thread.last_event_at.desc().nullslast())
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).all()
        return [ThreadCandidate.model_validate(row) for row in rows]

    async def batch_ranked_candidates(
        self,
        events: Sequence[ThreadEventSnapshot],
        *,
        limit: int = 40,
    ) -> dict[uuid.UUID, list[ThreadMatch]]:
        """Rank candidate threads for all unthreaded events with SQL cosine similarity."""
        if not events:
            return {}
        pool = await self.candidates(limit=limit)
        if not pool:
            return {event.id: [] for event in events}

        eligible_event_ids = [
            event.id for event in events if event.embedding_model is not None
        ]
        eligible_thread_ids = [
            candidate.id
            for candidate in pool
            if candidate.embedding_model is not None
        ]
        sims: dict[tuple[uuid.UUID, uuid.UUID], float] = {}
        if eligible_event_ids and eligible_thread_ids:
            distance = Thread.embedding.cosine_distance(Event.embedding)
            similarity = (1.0 - distance).label("similarity")
            sim_stmt = (
                select(
                    Event.id.label("event_id"),
                    Thread.id.label("thread_id"),
                    similarity,
                )
                .select_from(Event)
                .join(
                    Thread,
                    and_(
                        Thread.id.in_(eligible_thread_ids),
                        Thread.embedding.is_not(None),
                        Thread.embedding_model == Event.embedding_model,
                    ),
                )
                .where(Event.id.in_(eligible_event_ids))
                .where(Event.embedding.is_not(None))
            )
            for row in (await self._session.execute(sim_stmt)).all():
                if row.similarity is not None:
                    sims[(row.event_id, row.thread_id)] = float(row.similarity)

        ranked: dict[uuid.UUID, list[ThreadMatch]] = {}
        for event in events:
            event_entities = event.entities
            matches: list[ThreadMatch] = []
            for candidate in pool:
                embedding_similarity = (
                    max(0.0, sims.get((event.id, candidate.id), 0.0))
                    if (
                        event.embedding_model is not None
                        and event.embedding_model == candidate.embedding_model
                    )
                    else 0.0
                )
                entity_similarity = _jaccard(event_entities, candidate.entities)
                score = 0.70 * embedding_similarity + 0.30 * entity_similarity
                matches.append(
                    ThreadMatch(
                        candidate=candidate,
                        score=round(score, 4),
                        embedding_similarity=round(embedding_similarity, 4),
                        entity_similarity=round(entity_similarity, 4),
                    )
                )
            matches.sort(key=lambda match: match.score, reverse=True)
            ranked[event.id] = matches
        return ranked

    async def ranked_candidates(
        self,
        event: ThreadEventSnapshot,
        *,
        limit: int = 40,
    ) -> list[ThreadMatch]:
        """Rank candidate threads for a single event."""
        ranked = await self.batch_ranked_candidates([event], limit=limit)
        return ranked.get(event.id, [])

    async def run_lifecycle(
        self,
        *,
        now: datetime | None = None,
        dormant_days: int = THREAD_DORMANT_DAYS,
        ended_days: int = THREAD_ENDED_DAYS,
    ) -> dict[str, int]:
        moment = now or datetime.now(UTC)
        dormant_cutoff = moment - timedelta(days=dormant_days)
        ended_cutoff = moment - timedelta(days=ended_days)

        dormant = await self._session.execute(
            update(Thread)
            .where(Thread.status == ThreadStatus.ACTIVE)
            .where(Thread.last_event_at.is_not(None))
            .where(Thread.last_event_at < dormant_cutoff)
            .values(status=ThreadStatus.DORMANT)
            .execution_options(synchronize_session=False)
        )
        ended = await self._session.execute(
            update(Thread)
            .where(Thread.status == ThreadStatus.DORMANT)
            .where(Thread.last_event_at.is_not(None))
            .where(Thread.last_event_at < ended_cutoff)
            .values(
                status=ThreadStatus.ENDED,
                ended_at=moment,
            )
            .execution_options(synchronize_session=False)
        )
        return {
            "dormant": int(dormant.rowcount or 0)
            if isinstance(dormant, CursorResult)
            else 0,
            "ended": int(ended.rowcount or 0)
            if isinstance(ended, CursorResult)
            else 0,
        }

    async def count(self, status: ThreadStatus | None = None) -> int:
        stmt = select(func.count()).select_from(Thread)
        if status is not None:
            stmt = stmt.where(Thread.status == status)
        return int(await self._session.scalar(stmt) or 0)
