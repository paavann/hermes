from __future__ import annotations
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hermes_ai import (
    PREDEFINED_CATEGORIES,
    ThreadAssignmentInput,
)
from hermes_db.enums import ClusterDecisionKind, ThreadKind
from hermes_db.models.events.cluster_decision import ClusterDecision
from hermes_db.services import (
    ClusterDecisionEntry,
    ClusterDecisionService,
    ThreadEventSnapshot,
    ThreadMatch,
    ThreadService,
    ThreadSpec,
)
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services.event_views import thread_event_side, thread_side
from hermes_worker.services.pair_hashes import thread_pair_hash
from hermes_worker.services.pair_judge import (
    JudgeItem,
    judge_pairs,
    load_cached_decisions,
    parse_thread_decisions,
)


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

            cached_decisions: dict[str, ClusterDecision] = {}
            if pending:
                prompt_version = ctx.require_ai().threads.prompt_version
                cached_decisions = await load_cached_decisions(
                    session,
                    [
                        _thread_pair_hash(item.event, match, prompt_version)
                        for item in pending
                        for match in item.matches
                    ],
                )

        if auto_assignments:
            stats.add("assigned_auto", len(auto_assignments))

        llm_assignments: list[tuple[uuid.UUID, uuid.UUID]] = []
        cache_entries: list[ClusterDecisionEntry] = []
        if pending:
            llm_assignments, cache_entries = await self._resolve_pending(
                ctx,
                pending,
                stats,
                cached_decisions=cached_decisions,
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
        *,
        cached_decisions: Mapping[str, ClusterDecision],
    ) -> tuple[list[tuple[uuid.UUID, uuid.UUID]], list[ClusterDecisionEntry]]:
        assigner = ctx.require_ai().threads
        prompt_version = assigner.prompt_version
        items: list[JudgeItem[tuple[ThreadEventSnapshot, ThreadMatch]]] = []
        key_by_hash: dict[str, tuple[uuid.UUID, uuid.UUID]] = {}
        for item in pending:
            for match in item.matches:
                pair_hash = _thread_pair_hash(item.event, match, prompt_version)
                key_by_hash[pair_hash] = (item.event.id, match.candidate.id)
                items.append(
                    JudgeItem(
                        pair_hash=pair_hash,
                        payload=(item.event, match),
                    )
                )

        result = await judge_pairs(
            ctx,
            items=items,
            to_input=_thread_pair_input,
            call=assigner.assign,
            parse=parse_thread_decisions,
            limit=ctx.settings.THREAD_LLM_PAIRS_PER_RUN,
            batch_size=ctx.settings.THREAD_JUDGE_BATCH_SIZE,
            stats=stats,
            cached_decisions=cached_decisions,
        )
        decisions = {
            key_by_hash[pair_hash]: decision.decision
            for pair_hash, decision in result.decisions.items()
        }

        llm_assignments: list[tuple[uuid.UUID, uuid.UUID]] = []
        for item in pending:
            chosen: ThreadMatch | None = None
            for match in item.matches:
                decision = decisions.get((item.event.id, match.candidate.id))
                if decision is not ClusterDecisionKind.SAME:
                    continue
                if chosen is None or match.score > chosen.score:
                    chosen = match
            if chosen is not None:
                llm_assignments.append((item.event.id, chosen.candidate.id))

        return llm_assignments, result.cache_entries(
            model=assigner.model_name,
            prompt_version=prompt_version,
        )


def _thread_pair_hash(
    event: ThreadEventSnapshot,
    match: ThreadMatch,
    prompt_version: str,
) -> str:
    return thread_pair_hash(
        event.id,
        match.candidate.id,
        match.candidate.last_event_at,
        prompt_version,
    )


def _thread_pair_input(
    index: int,
    payload: tuple[ThreadEventSnapshot, ThreadMatch],
) -> ThreadAssignmentInput:
    event, match = payload
    return ThreadAssignmentInput(
        index=index,
        event=thread_event_side(event),
        thread=thread_side(match),
    )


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
