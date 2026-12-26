from __future__ import annotations
import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from hermes_ai import (
    RelationshipDirection,
    RelationshipEvalInput,
    RelationshipEventSide,
    RelationshipKind,
)
from hermes_db.enums import (
    ClusterDecisionKind,
    EventRelationshipType,
    EventStatus,
    SelectionTier,
)
from hermes_db.queries.events import (
    EventState,
    MergeRedirect,
    RelationshipAnchorEvent,
    RelationshipMergeEvent,
    RelationshipWrite,
    canonical_pair_key,
    merge,
    relationships,
)
from hermes_db.services import (
    ClusterDecisionEntry,
    ClusterDecisionService,
    ThreadService,
)
from sqlalchemy.ext.asyncio import AsyncSession
from hermes_worker.jobs.context import BudgetExhaustedError, JobContext
from hermes_worker.jobs.errors import format_error
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services import event_scoring
from hermes_worker.services.actors import format_actor_label
from hermes_worker.services.pair_score import entities_compatible


logger = logging.getLogger(__name__)

_PERSISTABLE_KINDS = frozenset(
    {
        RelationshipKind.CAUSED,
        RelationshipKind.FOLLOW_UP,
        RelationshipKind.REACTION,
        RelationshipKind.RELATED,
    }
)
_ENTITY_RECALL_MIN_COSINE = 0.50
MAX_ACTOR_NEIGHBORS_PER_EVENT = 6


@dataclass(frozen=True, slots=True)
class _CandidatePair:
    key: tuple[uuid.UUID, uuid.UUID]
    left: RelationshipAnchorEvent
    right: RelationshipAnchorEvent
    similarity: float
    entity_matches: int
    pair_hash: str


class RelationshipStage:
    name = StageName.RELATIONSHIP

    async def run(self, ctx: JobContext) -> StageStats:
        settings = ctx.settings
        now = datetime.now(UTC)
        since = now - timedelta(days=settings.RELATIONSHIP_WINDOW_DAYS)
        stats = StageStats()

        async with ctx.session_factory() as session:
            anchors = await relationships.recent_anchor_events(
                session,
                since=since,
                limit=settings.RELATIONSHIP_EVENT_LIMIT,
            )
            stats.add("events", len(anchors))
            if len(anchors) < 2:
                return stats

            raw_pairs = await self._recall_pairs(
                ctx,
                session,
                anchors,
                since=since,
            )
            stats.add("pairs_recalled", len(raw_pairs))
            if not raw_pairs:
                return stats

            prompt_version = ctx.require_ai().relationships.prompt_version
            ordered_pairs = [
                _build_candidate_pair(
                    left, right, similarity, entity_matches, prompt_version
                )
                for left, right, similarity, entity_matches in raw_pairs.values()
            ]
            existing_hashes = await relationships.existing_pair_hashes(
                session,
                [pair.key for pair in ordered_pairs],
            )
            remaining_pairs = [
                pair
                for pair in ordered_pairs
                if existing_hashes.get(pair.key) != pair.pair_hash
            ]
            skipped_existing = len(ordered_pairs) - len(remaining_pairs)
            if skipped_existing:
                stats.add("skipped_existing", skipped_existing)

            cached_by_hash = await ClusterDecisionService(session).get_many(
                [pair.pair_hash for pair in remaining_pairs]
            )
            uncached = [
                pair
                for pair in remaining_pairs
                if pair.pair_hash not in cached_by_hash
            ]
            skipped_cached = len(remaining_pairs) - len(uncached)
            if skipped_cached:
                stats.add("skipped_cached", skipped_cached)

        uncached.sort(
            key=lambda pair: (pair.similarity, pair.entity_matches),
            reverse=True,
        )
        allowed = uncached[: settings.RELATIONSHIP_LLM_PAIRS_PER_RUN]
        if len(allowed) < len(uncached):
            stats.add("pairs_deferred", len(uncached) - len(allowed))
        if not allowed:
            return stats

        await self._classify_and_persist(ctx, allowed, stats, now=now)
        return stats

    async def _recall_pairs(
        self,
        ctx: JobContext,
        session: AsyncSession,
        anchors: Sequence[RelationshipAnchorEvent],
        *,
        since: datetime,
    ) -> dict[
        tuple[uuid.UUID, uuid.UUID],
        tuple[RelationshipAnchorEvent, RelationshipAnchorEvent, float, int],
    ]:
        settings = ctx.settings
        pair_scores: dict[
            tuple[uuid.UUID, uuid.UUID],
            tuple[RelationshipAnchorEvent, RelationshipAnchorEvent, float, int],
        ] = {}
        by_id: dict[uuid.UUID, RelationshipAnchorEvent] = {
            anchor.id: anchor for anchor in anchors
        }

        neighbor_pairs, extra_neighbors = await relationships.batch_neighbor_candidates(
            session,
            anchors,
            since=since,
            min_embedding_sim=settings.RELATIONSHIP_MIN_EMBEDDING_SIM,
            limit_per_event=settings.RELATIONSHIP_NEIGHBORS_PER_EVENT,
        )
        by_id.update(extra_neighbors)

        for anchor_id, neighbor_id, similarity in neighbor_pairs:
            anchor = by_id.get(anchor_id)
            neighbor = by_id.get(neighbor_id)
            if anchor is None or neighbor is None or anchor.id == neighbor.id:
                continue
            left, right = _ordered_pair(anchor, neighbor)
            key = canonical_pair_key(left.id, right.id)
            entity_matches = _soft_match_count(left.entities, right.entities)
            existing = pair_scores.get(key)
            if existing is None or similarity > existing[2]:
                pair_scores[key] = (left, right, similarity, entity_matches)

        overlap_candidates: list[
            tuple[
                tuple[uuid.UUID, uuid.UUID],
                RelationshipAnchorEvent,
                RelationshipAnchorEvent,
                int,
                int,
            ]
        ] = []
        cosine_keys: list[tuple[uuid.UUID, uuid.UUID]] = []

        for idx, left_anchor in enumerate(anchors):
            has_entities = bool(left_anchor.entities)
            has_actors = bool(left_anchor.actor_keys)
            if not has_entities and not has_actors:
                continue
            for right_anchor in anchors[idx + 1 :]:
                entity_matches = (
                    _soft_match_count(left_anchor.entities, right_anchor.entities)
                    if has_entities and right_anchor.entities
                    else 0
                )
                actor_matches = (
                    _soft_match_count(left_anchor.actor_keys, right_anchor.actor_keys)
                    if has_actors and right_anchor.actor_keys
                    else 0
                )
                if entity_matches == 0 and actor_matches == 0:
                    continue
                left, right = _ordered_pair(left_anchor, right_anchor)
                key = canonical_pair_key(left.id, right.id)
                if key in pair_scores:
                    continue
                overlap_candidates.append(
                    (key, left, right, entity_matches, actor_matches)
                )
                if (
                    left.embedding_model is not None
                    and right.embedding_model is not None
                    and left.embedding_model == right.embedding_model
                ):
                    cosine_keys.append(key)

        cosines = (
            await relationships.pair_cosine_similarities(session, cosine_keys)
            if cosine_keys
            else {}
        )
        actor_candidate_buckets: dict[
            uuid.UUID,
            list[tuple[RelationshipAnchorEvent, RelationshipAnchorEvent, float, int]],
        ] = {}

        for key, left, right, entity_matches, actor_matches in overlap_candidates:
            similarity = cosines.get(key, 0.0)
            if actor_matches > 0:
                combined = max(entity_matches, actor_matches)
                actor_candidate_buckets.setdefault(left.id, []).append(
                    (left, right, similarity, combined)
                )
                actor_candidate_buckets.setdefault(right.id, []).append(
                    (left, right, similarity, combined)
                )
                continue

            has_both_embeddings = (
                left.embedding_model is not None
                and right.embedding_model is not None
                and left.embedding_model == right.embedding_model
            )
            if (
                entity_matches < 2
                and has_both_embeddings
                and similarity < _ENTITY_RECALL_MIN_COSINE
            ):
                continue
            pair_scores[key] = (left, right, similarity, entity_matches)

        for candidates in actor_candidate_buckets.values():
            candidates.sort(key=lambda entry: (entry[3], entry[2]), reverse=True)
            for left, right, similarity, match_count in candidates[
                :MAX_ACTOR_NEIGHBORS_PER_EVENT
            ]:
                key = canonical_pair_key(left.id, right.id)
                if key not in pair_scores:
                    pair_scores[key] = (left, right, similarity, match_count)

        return pair_scores

    async def _classify_and_persist(
        self,
        ctx: JobContext,
        pairs: Sequence[_CandidatePair],
        stats: StageStats,
        *,
        now: datetime,
    ) -> None:
        settings = ctx.settings
        classifier = ctx.require_ai().relationships
        prompt_version = classifier.prompt_version

        edge_writes: list[RelationshipWrite] = []
        same_incident_candidates: list[tuple[_CandidatePair, float]] = []
        cache_entries: list[ClusterDecisionEntry] = []

        for batch in batched(pairs, settings.RELATIONSHIP_BATCH_SIZE, strict=False):
            try:
                ctx.budget.reserve_llm_calls(1)
            except BudgetExhaustedError:
                stats.add("budget_exhausted")
                logger.warning("llm budget exhausted during relationship discovery.")
                break

            stats.add("classification_calls")
            inputs = [
                RelationshipEvalInput(
                    index=index,
                    left=_event_side(pair.left),
                    right=_event_side(pair.right),
                )
                for index, pair in enumerate(batch)
            ]
            response = await classifier.classify(inputs)
            if response is None:
                stats.add("classification_failed")
                continue

            by_index = {decision.index: decision for decision in response.decisions}
            for index, pair in enumerate(batch):
                decision = by_index.get(index)
                if decision is None:
                    stats.add("classification_missing")
                    continue

                if decision.relationship == RelationshipKind.SAME_INCIDENT:
                    same_incident_candidates.append((pair, decision.confidence))
                    cache_entries.append(
                        {
                            "pair_hash": pair.pair_hash,
                            "decision": ClusterDecisionKind.SAME,
                            "confidence": decision.confidence,
                            "model": classifier.model_name,
                            "prompt_version": prompt_version,
                        }
                    )
                    continue

                if (
                    decision.relationship not in _PERSISTABLE_KINDS
                    or decision.confidence < settings.RELATIONSHIP_MIN_CONFIDENCE
                    or not decision.rationale.strip()
                ):
                    cache_entries.append(
                        {
                            "pair_hash": pair.pair_hash,
                            "decision": ClusterDecisionKind.DIFFERENT,
                            "confidence": decision.confidence,
                            "model": classifier.model_name,
                            "prompt_version": prompt_version,
                        }
                    )
                    stats.add("rejected_unrelated")
                    continue

                source_id, target_id = (
                    (pair.right.id, pair.left.id)
                    if decision.direction == RelationshipDirection.RIGHT_TO_LEFT
                    else (pair.left.id, pair.right.id)
                )
                edge_writes.append(
                    RelationshipWrite(
                        source_event_id=source_id,
                        target_event_id=target_id,
                        relationship_type=EventRelationshipType(
                            decision.relationship.value
                        ),
                        confidence=decision.confidence,
                        rationale=decision.rationale,
                        pair_hash=pair.pair_hash,
                    )
                )

        if not edge_writes and not same_incident_candidates and not cache_entries:
            return

        try:
            async with ctx.session_factory() as session:
                if edge_writes:
                    await relationships.upsert_relationships(
                        session,
                        edge_writes,
                        now=now,
                    )
                    stats.add("relationships_saved", len(edge_writes))

                if same_incident_candidates:
                    await _apply_same_incident_merges(
                        session,
                        same_incident_candidates,
                        min_confidence=settings.RELATIONSHIP_MIN_CONFIDENCE,
                        now=now,
                        stats=stats,
                    )

                if cache_entries:
                    await ClusterDecisionService(session).save_many(cache_entries)
                await session.commit()
        except Exception as exc:
            logger.error(
                "persisting relationship batch failed: %s.",
                format_error(exc),
                exc_info=True,
            )
            stats.add("persist_errors")


async def _apply_same_incident_merges(
    session: AsyncSession,
    candidates: Sequence[tuple[_CandidatePair, float]],
    *,
    min_confidence: float,
    now: datetime,
    stats: StageStats,
) -> None:
    """Validate live guards once and batch-merge approved SAME_INCIDENT pairs."""
    confident = [
        pair for pair, confidence in candidates if confidence >= min_confidence
    ]
    rejected = len(candidates) - len(confident)
    if not confident:
        stats.add("rejected_same_incident", rejected)
        return

    live_ids = [
        event_id
        for pair in confident
        for event_id in (pair.left.id, pair.right.id)
    ]
    live_events = await relationships.live_merge_events(session, live_ids)
    effective_threads = {
        event_id: event.thread_id for event_id, event in live_events.items()
    }
    merged_ids: set[uuid.UUID] = set()
    redirects: list[MergeRedirect] = []

    for pair in confident:
        left_ev = live_events.get(pair.left.id)
        right_ev = live_events.get(pair.right.id)
        if not _can_auto_merge(left_ev, right_ev, merged_ids, effective_threads):
            rejected += 1
            continue
        assert left_ev is not None and right_ev is not None

        survivor, loser = _pick_merge_survivor(left_ev, right_ev)
        if (
            effective_threads.get(survivor.id) is None
            and effective_threads.get(loser.id) is not None
        ):
            effective_threads[survivor.id] = effective_threads[loser.id]
        merged_ids.add(loser.id)
        redirects.append(
            MergeRedirect(
                loser_id=loser.id,
                survivor_id=survivor.id,
                reason="rel:same_incident",
            )
        )

    if not redirects:
        if rejected:
            stats.add("rejected_same_incident", rejected)
        return

    parent = {item.loser_id: item.survivor_id for item in redirects}

    def root_of(event_id: uuid.UUID) -> uuid.UUID:
        while event_id in parent:
            event_id = parent[event_id]
        return event_id

    inherited_threads: dict[uuid.UUID, uuid.UUID] = {}
    for item in redirects:
        root_id = root_of(item.survivor_id)
        root_ev = live_events[root_id]
        loser_ev = live_events[item.loser_id]
        if (
            root_ev.thread_id is None
            and loser_ev.thread_id is not None
            and root_id not in inherited_threads
        ):
            inherited_threads[root_id] = loser_ev.thread_id

    aggregates = await merge.apply_merges(
        session,
        redirects,
        inherited_threads=inherited_threads,
        now=now,
    )
    applied = [item for item in redirects if root_of(item.survivor_id) in aggregates]
    rejected += len(redirects) - len(applied)
    if rejected:
        stats.add("rejected_same_incident", rejected)
    if applied:
        stats.add("merged_same_incident", len(applied))

    survivor_states = [
        EventState(
            id=survivor_id,
            impact_level=live_events[survivor_id].impact_level,
            verification_status=aggregate.verification_status,
            latest_published_at=aggregate.latest_published_at,
            event_time=live_events[survivor_id].event_time,
            selection_tier=live_events[survivor_id].selection_tier,
        )
        for survivor_id, aggregate in aggregates.items()
    ]
    if survivor_states:
        await event_scoring.rescore_events(session, survivor_states, now=now)

    affected_threads = {
        thread_id
        for item in applied
        for thread_id in (
            live_events[root_of(item.survivor_id)].thread_id,
            live_events[item.loser_id].thread_id,
        )
        if thread_id is not None
    }
    if affected_threads:
        await ThreadService(session).recompute_many(sorted(affected_threads), now=now)


def _ordered_pair(
    left: RelationshipAnchorEvent,
    right: RelationshipAnchorEvent,
) -> tuple[RelationshipAnchorEvent, RelationshipAnchorEvent]:
    return (left, right) if left.id <= right.id else (right, left)


def _soft_match_count(left: frozenset[str], right: frozenset[str]) -> int:
    matches = 0
    for l_item in left:
        if any(entities_compatible(l_item, r_item) > 0.0 for r_item in right):
            matches += 1
    return matches


def _event_version_key(event: RelationshipAnchorEvent) -> str:
    base = event.member_hash or f"v{event.version}"
    if event.actor_keys:
        return f"{base}|actors={','.join(sorted(event.actor_keys))}"
    return base


def _build_candidate_pair(
    left: RelationshipAnchorEvent,
    right: RelationshipAnchorEvent,
    similarity: float,
    entity_matches: int,
    prompt_version: str,
) -> _CandidatePair:
    ordered_left, ordered_right = _ordered_pair(left, right)
    key = canonical_pair_key(ordered_left.id, ordered_right.id)
    payload = "|".join(
        [
            "rel",
            str(key[0]),
            str(key[1]),
            _event_version_key(ordered_left),
            _event_version_key(ordered_right),
            prompt_version,
        ]
    )
    pair_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return _CandidatePair(
        key=key,
        left=ordered_left,
        right=ordered_right,
        similarity=similarity,
        entity_matches=entity_matches,
        pair_hash=pair_hash,
    )


def _event_side(event: RelationshipAnchorEvent) -> RelationshipEventSide:
    occurred_at = (
        event.event_time or event.latest_published_at or event.first_reported_at
    )
    actors = [
        formatted
        for actor in event.actors[:8]
        if (formatted := format_actor_label(actor))
    ]
    return RelationshipEventSide(
        headline=event.ai_headline[:500],
        summary=event.ai_summary,
        entities=sorted(event.entities)[:10],
        actors=actors,
        location=event.location_name,
        country_code=event.country_code,
        occurred_at=occurred_at.isoformat(),
        category=event.category,
    )


def _can_auto_merge(
    left: RelationshipMergeEvent | None,
    right: RelationshipMergeEvent | None,
    merged_ids: set[uuid.UUID],
    effective_threads: dict[uuid.UUID, uuid.UUID | None],
) -> bool:
    if left is None or right is None or left.id == right.id:
        return False
    if left.id in merged_ids or right.id in merged_ids:
        return False
    allowed_statuses = (EventStatus.ACTIVE, EventStatus.STALE)
    for event in (left, right):
        if event.merged_into_id is not None:
            return False
        if event.status not in allowed_statuses:
            return False
        if event.selection_tier == SelectionTier.DROP:
            return False
    left_thread = effective_threads.get(left.id)
    right_thread = effective_threads.get(right.id)
    return not (
        left_thread is not None
        and right_thread is not None
        and left_thread != right_thread
    )


def _pick_merge_survivor(
    left: RelationshipMergeEvent,
    right: RelationshipMergeEvent,
) -> tuple[RelationshipMergeEvent, RelationshipMergeEvent]:
    left_key = (
        left.article_count,
        float(left.importance_score),
        -(left.first_reported_at.timestamp()),
        -int(left.id.int),
    )
    right_key = (
        right.article_count,
        float(right.importance_score),
        -(right.first_reported_at.timestamp()),
        -int(right.id.int),
    )
    return (left, right) if left_key >= right_key else (right, left)
