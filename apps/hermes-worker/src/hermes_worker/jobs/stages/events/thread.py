from __future__ import annotations
import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from hermes_ai import (
    PREDEFINED_CATEGORIES,
    ThreadAssignmentInput,
    ThreadDecision,
    ThreadEventSide,
    ThreadSide,
)
from hermes_db.enums import ClusterDecisionKind, ThreadKind
from hermes_db.services import (
    ClusterDecisionEntry,
    ClusterDecisionService,
    ThreadEventSnapshot,
    ThreadMatch,
    ThreadService,
    ThreadSpec,
)
from hermes_worker.jobs.context import BudgetExhaustedError, JobContext
from hermes_worker.jobs.stages.types import StageName, StageStats


logger = logging.getLogger(__name__)

THREAD_AUTO_THRESHOLD = 0.85
THREAD_GRAY_THRESHOLD = 0.70
MAX_GRAY_CANDIDATES = 3
MAX_NEW_THREADS_PER_RUN = 10
DEVELOPING_WINDOW_HOURS = 72


@dataclass(frozen=True, slots=True)
class _PendingEvent:
    event: ThreadEventSnapshot
    matches: tuple[ThreadMatch, ...]


@dataclass(frozen=True, slots=True)
class _Decision:
    kind: ThreadDecision
    confidence: float


class ThreadStage:
    name = StageName.THREAD

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()
        now = datetime.now(UTC)

        async with ctx.session_factory() as session:
            service = ThreadService(session)
            events = await service.unthreaded_events(
                limit=ctx.settings.THREAD_EVENT_LIMIT
            )
            stats.add("unthreaded", len(events))
            if not events:
                return stats
            ranked_by_event = await service.batch_ranked_candidates(
                events,
                limit=ctx.settings.THREAD_CANDIDATE_LIMIT,
            )

        pending: list[_PendingEvent] = []
        auto_assignments: list[tuple[uuid.UUID, uuid.UUID]] = []
        for event in events:
            matches = ranked_by_event.get(event.id, ())
            best = matches[0] if matches else None
            if best is not None and best.score >= THREAD_AUTO_THRESHOLD:
                auto_assignments.append((event.id, best.candidate.id))
            elif best is not None and best.score >= THREAD_GRAY_THRESHOLD:
                pending.append(
                    _PendingEvent(
                        event=event,
                        matches=tuple(matches[:MAX_GRAY_CANDIDATES]),
                    )
                )
            else:
                stats.add("unmatched")

        if auto_assignments:
            stats.add("assigned_auto", len(auto_assignments))

        llm_assignments: list[tuple[uuid.UUID, uuid.UUID]] = []
        cache_entries: list[ClusterDecisionEntry] = []
        if pending:
            llm_assignments, cache_entries = await self._resolve_pending(
                ctx,
                pending,
                stats,
            )
            if llm_assignments:
                stats.add("assigned_llm", len(llm_assignments))

        assigned_ids = {
            event_id for event_id, _thread_id in [*auto_assignments, *llm_assignments]
        }
        remaining = [event for event in events if event.id not in assigned_ids]
        planned_threads = _plan_new_threads(
            remaining,
            min_group=ctx.settings.THREAD_MIN_GROUP,
            stats=stats,
        )

        all_assignments = [*auto_assignments, *llm_assignments]
        if not cache_entries and not planned_threads and not all_assignments:
            return stats

        async with ctx.session_factory() as session:
            if cache_entries:
                await ClusterDecisionService(session).save_many(cache_entries)
            service = ThreadService(session)
            if planned_threads:
                created = await service.create_threads(
                    [spec for spec, _group in planned_threads]
                )
                for thread, (spec, group) in zip(
                    created,
                    planned_threads,
                    strict=True,
                ):
                    for event in group:
                        all_assignments.append((event.id, thread.id))
                    stats.add(f"thread_kind_{spec.kind.value.lower()}")
                stats.add("threads_created", len(created))
                stats.add(
                    "events_grouped",
                    sum(len(group) for _spec, group in planned_threads),
                )
            if all_assignments:
                await service.assign_events(all_assignments, now=now)
            await session.commit()

        return stats

    async def _resolve_pending(
        self,
        ctx: JobContext,
        pending: Sequence[_PendingEvent],
        stats: StageStats,
    ) -> tuple[list[tuple[uuid.UUID, uuid.UUID]], list[ClusterDecisionEntry]]:
        assigner = ctx.require_ai().threads
        prompt_version = assigner.prompt_version
        decisions: dict[tuple[uuid.UUID, uuid.UUID], _Decision] = {}
        pair_items = [
            (
                item.event,
                match,
                _pair_hash(item.event.id, match, prompt_version),
            )
            for item in pending
            for match in item.matches
        ]

        async with ctx.session_factory() as session:
            cached_by_hash = await ClusterDecisionService(session).get_many(
                [pair_hash for _, _, pair_hash in pair_items]
            )

        uncached: list[tuple[ThreadEventSnapshot, ThreadMatch]] = []
        hash_by_pair: dict[tuple[uuid.UUID, uuid.UUID], str] = {}
        for event, match, pair_hash in pair_items:
            key = (event.id, match.candidate.id)
            hash_by_pair[key] = pair_hash
            cached = cached_by_hash.get(pair_hash)
            if cached is None:
                uncached.append((event, match))
                continue
            decisions[key] = _Decision(
                kind=ThreadDecision(cached.decision.value),
                confidence=cached.confidence or 0.0,
            )
            stats.add("judge_cached")

        cache_entries: list[ClusterDecisionEntry] = []
        if uncached:
            allowed = list(uncached)[: max(0, ctx.settings.THREAD_LLM_PAIRS_PER_RUN)]
            if len(allowed) < len(uncached):
                stats.add("judge_budget_spent")
            for batch in batched(
                allowed,
                ctx.settings.THREAD_JUDGE_BATCH_SIZE,
                strict=False,
            ):
                inputs = [
                    ThreadAssignmentInput(
                        index=index,
                        event=_event_side(event),
                        thread=_thread_side(match),
                    )
                    for index, (event, match) in enumerate(batch)
                ]
                try:
                    ctx.budget.reserve_llm_calls(1)
                except BudgetExhaustedError:
                    stats.add("budget_exhausted")
                    logger.warning("llm budget exhausted during thread assignment.")
                    break
                stats.add("judge_calls")
                response = await assigner.assign(inputs)
                if response is None:
                    stats.add("judge_failed")
                    continue
                by_index = {d.index: d for d in response.decisions}
                for index, (event, match) in enumerate(batch):
                    decision = by_index.get(index)
                    if decision is None:
                        stats.add("judge_missing")
                        continue
                    key = (event.id, match.candidate.id)
                    decisions[key] = _Decision(
                        kind=decision.decision,
                        confidence=decision.confidence,
                    )
                    if key in hash_by_pair:
                        cache_entries.append(
                            ClusterDecisionEntry(
                                pair_hash=hash_by_pair[key],
                                decision=ClusterDecisionKind(decision.decision.value),
                                confidence=decision.confidence,
                                model=assigner.model_name,
                                prompt_version=prompt_version,
                            )
                        )
                    stats.add(f"decision_{decision.decision.value.lower()}")

        llm_assignments: list[tuple[uuid.UUID, uuid.UUID]] = []
        for item in pending:
            chosen: tuple[ThreadMatch, _Decision] | None = None
            for match in item.matches:
                decision = decisions.get((item.event.id, match.candidate.id))
                if decision is None or decision.kind != ThreadDecision.SAME:
                    continue
                if chosen is None or match.score > chosen[0].score:
                    chosen = (match, decision)
            if chosen is not None:
                llm_assignments.append((item.event.id, chosen[0].candidate.id))

        return llm_assignments, cache_entries


def _plan_new_threads(
    events: Sequence[ThreadEventSnapshot],
    *,
    min_group: int,
    stats: StageStats,
) -> list[tuple[ThreadSpec, list[ThreadEventSnapshot]]]:
    groups: dict[tuple[str, ...], list[ThreadEventSnapshot]] = {}
    for event in events:
        key = _group_key(event)
        if key is None:
            stats.add("ungrouped")
            continue
        groups.setdefault(key, []).append(event)

    eligible = sorted(
        (group for group in groups.values() if len(group) >= min_group),
        key=lambda group: (-len(group), group[0].id),
    )[:MAX_NEW_THREADS_PER_RUN]

    planned: list[tuple[ThreadSpec, list[ThreadEventSnapshot]]] = []
    for group in eligible:
        lead = max(group, key=lambda event: event.importance_score)
        entities = _group_entities(group)
        display = PREDEFINED_CATEGORIES.get(lead.category, {}).get(
            "display_name",
            lead.category,
        )
        name = (
            f"{entities[0].title()} — {display}"
            if entities
            else f"{display} — {lead.ai_headline[:120]}"
        )
        timestamps = [
            event.latest_published_at or event.event_time or event.first_reported_at
            for event in group
        ]
        latest = max(timestamps)
        earliest = min(timestamps)
        kind = (
            ThreadKind.DEVELOPING
            if latest - earliest <= timedelta(hours=DEVELOPING_WINDOW_HOURS)
            else ThreadKind.TOPIC
        )
        spec = ThreadSpec(
            name=name,
            kind=kind,
            description=(lead.ai_summary or lead.ai_headline)[:1_500],
            entities=[{"name": entity, "kind": "OTHER"} for entity in entities[:12]],
            started_at=earliest,
            last_event_at=latest,
        )
        planned.append((spec, group))
    return planned


def _group_key(event: ThreadEventSnapshot) -> tuple[str, ...] | None:
    entities = sorted(event.entities)
    if not entities:
        return None
    if len(entities) >= 2:
        return (event.category, entities[0], entities[1])
    return (event.category, entities[0])


def _group_entities(group: Sequence[ThreadEventSnapshot]) -> list[str]:
    counts: dict[str, int] = {}
    for event in group:
        for entity in event.entities:
            counts[entity] = counts.get(entity, 0) + 1
    shared = [(entity, count) for entity, count in counts.items() if count >= 2]
    shared.sort(key=lambda item: (-item[1], item[0]))
    return [entity for entity, _count in shared[:3]]


def _pair_hash(
    event_id: uuid.UUID,
    candidate: ThreadMatch,
    prompt_version: str,
) -> str:
    last_event_at = (
        candidate.candidate.last_event_at.isoformat()
        if candidate.candidate.last_event_at is not None
        else "none"
    )
    payload = "|".join(
        [
            "thread",
            str(event_id),
            str(candidate.candidate.id),
            last_event_at,
            prompt_version,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _event_side(event: ThreadEventSnapshot) -> ThreadEventSide:
    location = event.locations[0] if event.locations else None
    occurred_at = event.event_time or event.latest_published_at
    return ThreadEventSide(
        headline=event.ai_headline[:500],
        summary=event.ai_summary,
        entities=sorted(event.entities)[:8],
        location=location,
        occurred_at=occurred_at.isoformat() if occurred_at is not None else None,
        category=event.category,
    )


def _thread_side(match: ThreadMatch) -> ThreadSide:
    candidate = match.candidate
    return ThreadSide(
        name=candidate.name,
        description=candidate.description,
        entities=sorted(candidate.entities)[:12],
        last_event_at=(
            candidate.last_event_at.isoformat()
            if candidate.last_event_at is not None
            else None
        ),
        event_count=candidate.event_count,
    )
