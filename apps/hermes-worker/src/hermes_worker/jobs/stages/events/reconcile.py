from __future__ import annotations
import hashlib
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from hermes_ai import PairJudgeInput, PairSide
from hermes_db.enums import ClusterDecisionKind
from hermes_db.queries.events import (
    EventPairState,
    EventState,
    MergeRedirect,
    canonical_pair_key,
    merge,
    relationships,
)
from hermes_db.services import (
    ClusterDecisionEntry,
    ClusterDecisionService,
    ThreadService,
)
from hermes_worker.jobs.context import BudgetExhaustedError, JobContext
from hermes_worker.jobs.errors import format_error
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services import event_scoring
from hermes_worker.services.actors import actor_name_keys, format_actor_label
from hermes_worker.services.pair_score import (
    MERGE_AUTO_THRESHOLD,
    MERGE_GRAY_THRESHOLD,
    PairScore,
    event_pair_passes_prefilter,
    score_event_pair,
)


logger = logging.getLogger(__name__)

JUDGE_BATCH_SIZE = 10


@dataclass(frozen=True, slots=True)
class _EventPair:
    left: EventPairState
    right: EventPairState
    left_entities: frozenset[str]
    right_entities: frozenset[str]
    score: PairScore


class ReconcileStage:
    name = StageName.RECONCILE

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()
        now = datetime.now(UTC)
        since = now - timedelta(hours=ctx.settings.EVENT_RECONCILE_WINDOW_HOURS)

        async with ctx.session_factory() as session:
            states = await merge.recent_states(
                session,
                since=since,
                limit=ctx.settings.EVENT_RECONCILE_LIMIT,
            )
            stats.add("events", len(states))
            if len(states) < 2:
                return stats
            event_ids = [item.id for item in states]
            families, entities = await merge.member_pair_inputs(session, event_ids)
            cosine_keys = _cosine_pair_keys(states)
            cosines = (
                await relationships.pair_cosine_similarities(session, cosine_keys)
                if cosine_keys
                else {}
            )

        for item in states:
            if item.actors:
                entities.setdefault(item.id, set()).update(actor_name_keys(item.actors))

        pairs = _candidate_pairs(states, families, entities, cosines)
        stats.add("pairs", len(pairs))
        if not pairs:
            return stats

        gray = [pair for pair in pairs if pair.score.score < MERGE_AUTO_THRESHOLD]
        decisions, cache_entries = await self._judge_gray(ctx, gray, stats)

        state_by_id = {item.id: item for item in states}
        redirects, redirect_reasons = _resolve_redirects(
            pairs,
            decisions,
            state_by_id,
            stats,
        )
        if not cache_entries and not redirects:
            return stats

        await _persist_reconciliation(
            ctx,
            now=now,
            cache_entries=cache_entries,
            redirects=redirects,
            redirect_reasons=redirect_reasons,
            state_by_id=state_by_id,
            stats=stats,
        )
        return stats

    async def _judge_gray(
        self,
        ctx: JobContext,
        pairs: Sequence[_EventPair],
        stats: StageStats,
    ) -> tuple[
        dict[tuple[uuid.UUID, uuid.UUID], tuple[str, float | None]],
        list[ClusterDecisionEntry],
    ]:
        if not pairs:
            return {}, []

        judge = ctx.require_ai().judge
        prompt_version = judge.merge_prompt_version
        pair_hashes = [_pair_hash(pair, prompt_version) for pair in pairs]
        async with ctx.session_factory() as session:
            cached_by_hash = await ClusterDecisionService(session).get_many(pair_hashes)

        decisions: dict[tuple[uuid.UUID, uuid.UUID], tuple[str, float | None]] = {}
        uncached: list[_EventPair] = []
        for pair, pair_hash in zip(pairs, pair_hashes, strict=True):
            cached = cached_by_hash.get(pair_hash)
            if cached is None:
                uncached.append(pair)
                continue
            decisions[(pair.left.id, pair.right.id)] = (
                cached.decision.value,
                cached.confidence,
            )
            stats.add("judge_cached")

        allowed = uncached[: max(0, ctx.settings.EVENT_MERGE_LLM_PAIRS_PER_RUN)]
        if len(allowed) < len(uncached):
            stats.add("judge_budget_spent")

        cache_entries: list[ClusterDecisionEntry] = []
        for batch in batched(allowed, JUDGE_BATCH_SIZE, strict=False):
            inputs = [
                PairJudgeInput(
                    index=index,
                    left=_event_side(pair.left, pair.left_entities),
                    right=_event_side(pair.right, pair.right_entities),
                )
                for index, pair in enumerate(batch)
            ]
            try:
                ctx.budget.reserve_llm_calls(1)
            except BudgetExhaustedError:
                stats.add("judge_budget_spent")
                logger.warning("llm budget exhausted during event reconciliation.")
                break
            stats.add("judge_calls")
            response = await judge.decide_merge(inputs)
            if response is None:
                stats.add("judge_failed")
                continue
            by_index = {decision.index: decision for decision in response.decisions}
            for index, pair in enumerate(batch):
                decision = by_index.get(index)
                if decision is None:
                    stats.add("judge_missing")
                    continue
                kind = decision.decision.value
                decisions[(pair.left.id, pair.right.id)] = (kind, decision.confidence)
                cache_entries.append(
                    ClusterDecisionEntry(
                        pair_hash=_pair_hash(pair, prompt_version),
                        decision=ClusterDecisionKind(kind),
                        confidence=decision.confidence,
                        model=judge.model_name,
                        prompt_version=prompt_version,
                    )
                )
                stats.add(f"decision_{kind.lower()}")

        return decisions, cache_entries


def _resolve_redirects(
    pairs: Sequence[_EventPair],
    decisions: Mapping[tuple[uuid.UUID, uuid.UUID], tuple[str, float | None]],
    state_by_id: Mapping[uuid.UUID, EventPairState],
    stats: StageStats,
) -> tuple[list[MergeRedirect], dict[uuid.UUID, str]]:
    """Group winning pairs into transitive components with one survivor each."""
    winning_edges: list[tuple[uuid.UUID, uuid.UUID, str]] = []
    for pair in pairs:
        if pair.score.score >= MERGE_AUTO_THRESHOLD:
            winning_edges.append((pair.left.id, pair.right.id, "auto"))
            continue
        decision = decisions.get((pair.left.id, pair.right.id))
        if decision is None or decision[0] != ClusterDecisionKind.SAME.value:
            stats.add("merge_skipped_gray")
            continue
        winning_edges.append((pair.left.id, pair.right.id, "llm:same"))

    if not winning_edges:
        return [], {}

    parent: dict[uuid.UUID, uuid.UUID] = {}
    best_reason: dict[uuid.UUID, str] = {}

    def find(node: uuid.UUID) -> uuid.UUID:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for left_id, right_id, reason in winning_edges:
        best_reason.setdefault(left_id, reason)
        best_reason.setdefault(right_id, reason)
        left_root = find(left_id)
        right_root = find(right_id)
        if left_root != right_root:
            parent[right_root] = left_root

    components: dict[uuid.UUID, list[EventPairState]] = {}
    for event_id in parent:
        components.setdefault(find(event_id), []).append(state_by_id[event_id])

    redirects: list[MergeRedirect] = []
    redirect_reasons: dict[uuid.UUID, str] = {}
    for group in components.values():
        if len(group) < 2:
            continue
        survivor = max(group, key=_survivor_rank)
        for event in group:
            if event.id == survivor.id:
                continue
            reason = best_reason[event.id]
            redirects.append(
                MergeRedirect(
                    loser_id=event.id,
                    survivor_id=survivor.id,
                    reason=reason,
                )
            )
            redirect_reasons[event.id] = reason
    return redirects, redirect_reasons


async def _persist_reconciliation(
    ctx: JobContext,
    *,
    now: datetime,
    cache_entries: Sequence[ClusterDecisionEntry],
    redirects: Sequence[MergeRedirect],
    redirect_reasons: Mapping[uuid.UUID, str],
    state_by_id: Mapping[uuid.UUID, EventPairState],
    stats: StageStats,
) -> None:
    """Save LLM cache entries and apply all merges in a single transaction."""
    try:
        async with ctx.session_factory() as session:
            if cache_entries:
                await ClusterDecisionService(session).save_many(cache_entries)
            if redirects:
                inherited_threads: dict[uuid.UUID, uuid.UUID] = {}
                for item in redirects:
                    survivor = state_by_id[item.survivor_id]
                    loser = state_by_id[item.loser_id]
                    if (
                        survivor.thread_id is None
                        and loser.thread_id is not None
                        and item.survivor_id not in inherited_threads
                    ):
                        inherited_threads[item.survivor_id] = loser.thread_id

                aggregates = await merge.apply_merges(
                    session,
                    redirects,
                    inherited_threads=inherited_threads,
                    now=now,
                )
                survivor_states = [
                    EventState(
                        id=survivor_id,
                        impact_level=state_by_id[survivor_id].impact_level,
                        verification_status=aggregate.verification_status,
                        latest_published_at=aggregate.latest_published_at,
                        event_time=state_by_id[survivor_id].event_time,
                        selection_tier=state_by_id[survivor_id].selection_tier,
                    )
                    for survivor_id, aggregate in aggregates.items()
                ]
                if survivor_states:
                    await event_scoring.rescore_events(
                        session,
                        survivor_states,
                        now=now,
                    )
                applied = [item for item in redirects if item.survivor_id in aggregates]
                affected_threads = {
                    thread_id
                    for item in applied
                    for thread_id in (
                        state_by_id[item.survivor_id].thread_id,
                        state_by_id[item.loser_id].thread_id,
                    )
                    if thread_id is not None
                }
                if affected_threads:
                    thread_service = ThreadService(session)
                    for thread_id in sorted(affected_threads):
                        await thread_service.recompute(thread_id, now=now)
                stats.add("merged", len(applied))
                noop = len(redirects) - len(applied)
                if noop:
                    stats.add("merge_noop", noop)
                for item in applied:
                    reason = redirect_reasons.get(item.loser_id, item.reason)
                    stats.add(f"merge_{reason.split(':', 1)[0]}")
            await session.commit()
    except Exception as exc:
        logger.error(
            "reconcile batch persistence failed: %s.",
            format_error(exc),
            exc_info=True,
        )
        stats.add("merge_errors")


def _survivor_rank(event: EventPairState) -> tuple[int, float]:
    return (event.article_count, -event.first_reported_at.timestamp())


def _cosine_pair_keys(
    states: Sequence[EventPairState],
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    keys: list[tuple[uuid.UUID, uuid.UUID]] = []
    for index, left in enumerate(states):
        if left.embedding_model is None:
            continue
        for right in states[index + 1 :]:
            if right.embedding_model != left.embedding_model:
                continue
            if event_pair_passes_prefilter(left, right):
                keys.append(canonical_pair_key(left.id, right.id))
    return keys


def _candidate_pairs(
    states: Sequence[EventPairState],
    families: dict[uuid.UUID, frozenset[uuid.UUID]],
    entities: dict[uuid.UUID, set[str]],
    cosines: Mapping[tuple[uuid.UUID, uuid.UUID], float] | None = None,
) -> list[_EventPair]:
    cosine_lookup = cosines or {}
    pairs: list[_EventPair] = []
    for index, left in enumerate(states):
        for right in states[index + 1 :]:
            left_entities = frozenset(entities.get(left.id, set()))
            right_entities = frozenset(entities.get(right.id, set()))
            shared = len(
                families.get(left.id, frozenset()) & families.get(right.id, frozenset())
            )
            score = score_event_pair(
                left,
                right,
                left_entities=left_entities,
                right_entities=right_entities,
                shared_families=shared,
                embedding_similarity=cosine_lookup.get(
                    canonical_pair_key(left.id, right.id),
                    0.0,
                ),
            )
            if score.veto is not None or score.score < MERGE_GRAY_THRESHOLD:
                continue
            pairs.append(
                _EventPair(
                    left=left,
                    right=right,
                    left_entities=left_entities,
                    right_entities=right_entities,
                    score=score,
                )
            )
    pairs.sort(key=lambda pair: pair.score.score, reverse=True)
    return pairs


def _event_side(state: EventPairState, entities: frozenset[str]) -> PairSide:
    occurred_at = state.event_time or state.latest_published_at
    summary = state.ai_summary
    actors = [
        formatted
        for actor in state.actors[:8]
        if (formatted := format_actor_label(actor))
    ]
    return PairSide(
        headline=state.ai_headline[:500],
        fact=(summary or "")[:400] or None,
        summary=summary,
        entities=sorted(entities)[:8],
        actors=actors,
        location=state.location_name,
        occurred_at=occurred_at.isoformat() if occurred_at is not None else None,
        category=state.category,
    )


def _pair_hash(pair: _EventPair, prompt_version: str) -> str:
    ordered = sorted(
        (pair.left, pair.right),
        key=lambda state: state.id,
    )
    payload = "|".join(
        [
            "merge",
            str(ordered[0].id),
            str(ordered[1].id),
            ordered[0].member_hash or "none",
            ordered[1].member_hash or "none",
            prompt_version,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
