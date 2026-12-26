from __future__ import annotations
import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hermes_ai import OccurrenceGroupAssignment, OccurrenceGroupInput, PairSide
from hermes_db.enums import ClusterDecisionKind
from hermes_db.queries.events import merge
from hermes_db.queries.events.merge import EventPairState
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


logger = logging.getLogger(__name__)

CONSOLIDATION_MIN_CONFIDENCE = 0.60


@dataclass(slots=True)
class _RunState:
    now: datetime
    llm_threads: int = 0
    stats: StageStats = field(default_factory=StageStats)


class ConsolidateStage:
    """Merge same-occurrence events that survived pairwise reconciliation.

    Pairwise judging only sees one article or event pair at a time, so
    coverage forms such as a preview, the milestone itself, and reactions to it
    can remain as separate pins. This stage sends a whole story thread to one
    LLM call and merges the events it assigns to the same occurrence.
    """

    name = StageName.CONSOLIDATE

    async def run(self, ctx: JobContext) -> StageStats:
        state = _RunState(now=datetime.now(UTC))
        settings = ctx.settings
        since = state.now - timedelta(hours=settings.EVENT_CONSOLIDATE_WINDOW_HOURS)

        async with ctx.session_factory() as session:
            threads = await merge.thread_states(
                session,
                since=since,
                thread_limit=settings.EVENT_CONSOLIDATE_THREAD_LIMIT,
            )
        state.stats.add("threads", len(threads))
        if not threads:
            return state.stats

        judge = ctx.require_ai().judge
        prompt_version = judge.consolidate_prompt_version
        considered: list[tuple[uuid.UUID, Sequence[EventPairState], str]] = []
        for thread_id, events in threads.items():
            limited = events[-settings.EVENT_CONSOLIDATE_THREAD_EVENT_LIMIT :]
            if len(limited) < 2:
                continue
            state.stats.add("threads_considered")
            considered.append(
                (thread_id, limited, _thread_hash(thread_id, limited, prompt_version))
            )
        if not considered:
            return state.stats

        async with ctx.session_factory() as session:
            cached_by_hash = await ClusterDecisionService(session).get_many(
                [cache_key for _, _, cache_key in considered]
            )
            uncached: list[tuple[uuid.UUID, Sequence[EventPairState], str]] = []
            for thread_id, limited, cache_key in considered:
                cached = cached_by_hash.get(cache_key)
                if (
                    cached is not None
                    and cached.decision == ClusterDecisionKind.DIFFERENT
                ):
                    state.stats.add("consolidation_cached")
                    continue
                uncached.append((thread_id, limited, cache_key))

            limit = settings.EVENT_CONSOLIDATE_LLM_THREADS_PER_RUN
            allowed_count = max(0, limit - state.llm_threads)
            allowed = uncached[:allowed_count]
            if len(allowed) < len(uncached):
                state.stats.add(
                    "consolidation_budget_spent",
                    len(uncached) - len(allowed),
                )
            all_event_ids = [
                event.id
                for _, limited, _ in allowed
                for event in limited
            ]
            entities = (
                await merge.candidate_entities(session, all_event_ids)
                if all_event_ids
                else {}
            )

        cache_entries: list[ClusterDecisionEntry] = []
        for thread_id, limited, cache_key in allowed:
            try:
                await self._consolidate_thread(
                    ctx,
                    thread_id,
                    limited,
                    cache_key,
                    entities,
                    prompt_version,
                    cache_entries,
                    state,
                )
            except BudgetExhaustedError:
                state.stats.add("budget_exhausted")
                logger.warning("llm budget exhausted during event consolidation.")
                break

        if cache_entries:
            async with ctx.session_factory() as session:
                await ClusterDecisionService(session).save_many(cache_entries)
                await session.commit()
            state.stats.add("consolidation_cached", len(cache_entries))

        return state.stats

    async def _consolidate_thread(
        self,
        ctx: JobContext,
        thread_id: uuid.UUID,
        events: Sequence[EventPairState],
        cache_key: str,
        entities: dict[uuid.UUID, set[str]],
        prompt_version: str,
        cache_entries: list[ClusterDecisionEntry],
        state: _RunState,
    ) -> None:
        thread_entities: dict[uuid.UUID, frozenset[str]] = {}
        for event in events:
            combined = set(entities.get(event.id, set()))
            if event.actors:
                combined.update(actor_name_keys(event.actors))
            thread_entities[event.id] = frozenset(combined)

        inputs = [
            OccurrenceGroupInput(
                index=index,
                event=_event_side(event, thread_entities[event.id]),
            )
            for index, event in enumerate(events)
        ]

        ctx.budget.reserve_llm_calls(1)
        state.llm_threads += 1
        state.stats.add("consolidation_calls")
        response = await ctx.require_ai().judge.consolidate(inputs)
        if response is None:
            state.stats.add("consolidation_failed")
            return

        assignments = {
            assignment.index: assignment
            for assignment in response.assignments
            if 0 <= assignment.index < len(events)
        }
        state.stats.add("assignments", len(assignments))
        groups = _occurrence_groups(events, assignments, state)

        merged = False
        merge_failed = False
        for group in groups:
            try:
                merged = await self._merge_group(ctx, thread_id, group, state) or merged
            except Exception as exc:
                logger.error(
                    "thread %s occurrence merge failed: %s.",
                    thread_id,
                    format_error(exc),
                    exc_info=True,
                )
                state.stats.add("merge_errors")
                merge_failed = True

        if not merged and not merge_failed and _clean_partition(events, assignments):
            cache_entries.append(
                ClusterDecisionEntry(
                    pair_hash=cache_key,
                    decision=ClusterDecisionKind.DIFFERENT,
                    confidence=None,
                    model=ctx.require_ai().judge.model_name,
                    prompt_version=prompt_version,
                )
            )

    async def _merge_group(
        self,
        ctx: JobContext,
        thread_id: uuid.UUID,
        group: Sequence[EventPairState],
        state: _RunState,
    ) -> bool:
        if len(group) < 2:
            return False
        countries = {
            event.country_code.upper()
            for event in group
            if event.country_code is not None
        }
        if len(countries) > 1:
            # Same-occurrence coverage rarely crosses a national border. When
            # the model groups a statement or reaction in another capital with
            # the occurrence it comments on, keep the pins separate.
            logger.info(
                "skipping occurrence group across countries %s in thread %s.",
                sorted(countries),
                thread_id,
            )
            state.stats.add("merge_skipped_country")
            return False

        survivor = _survivor(group)
        merged = False
        async with ctx.session_factory() as session:
            for loser in group:
                if loser.id == survivor.id:
                    continue
                try:
                    if not await merge.merge(
                        session,
                        survivor_id=survivor.id,
                        loser_id=loser.id,
                        reason="llm:occurrence",
                        now=state.now,
                    ):
                        state.stats.add("merge_noop")
                        continue
                except Exception as exc:
                    logger.error(
                        "occurrence merge %s/%s failed: %s.",
                        survivor.id,
                        loser.id,
                        format_error(exc),
                        exc_info=True,
                    )
                    state.stats.add("merge_errors")
                    continue
                merged = True
                state.stats.add("merged")

            if merged:
                await event_scoring.rescore(
                    session,
                    survivor.id,
                    now=state.now,
                )
                await ThreadService(session).recompute(
                    thread_id,
                    now=state.now,
                )
                await session.commit()
        return merged


def _occurrence_groups(
    events: Sequence[EventPairState],
    assignments: dict[int, OccurrenceGroupAssignment],
    state: _RunState,
) -> list[list[EventPairState]]:
    by_occurrence: dict[int, list[EventPairState]] = {}
    for index, event in enumerate(events):
        assignment = assignments.get(index)
        if assignment is None:
            state.stats.add("assignment_missing")
            continue
        if assignment.confidence < CONSOLIDATION_MIN_CONFIDENCE:
            state.stats.add("assignment_low_confidence")
            continue
        by_occurrence.setdefault(assignment.occurrence, []).append(event)
    groups = [group for group in by_occurrence.values() if len(group) > 1]
    state.stats.add("occurrence_groups", len(groups))
    return groups


def _clean_partition(
    events: Sequence[EventPairState],
    assignments: dict[int, OccurrenceGroupAssignment],
) -> bool:
    if len(assignments) != len(events):
        return False
    occurrences = {assignment.occurrence for assignment in assignments.values()}
    return len(occurrences) == len(events)


def _survivor(group: Sequence[EventPairState]) -> EventPairState:
    return max(
        group,
        key=lambda event: (
            event.article_count,
            -event.first_reported_at.timestamp(),
        ),
    )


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


def _thread_hash(
    thread_id: uuid.UUID,
    events: Sequence[EventPairState],
    prompt_version: str,
) -> str:
    payload = "|".join(
        [
            "consolidate",
            str(thread_id),
            *(f"{event.id}:{event.member_hash or 'none'}" for event in events),
            prompt_version,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
