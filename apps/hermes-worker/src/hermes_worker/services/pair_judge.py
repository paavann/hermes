"""Shared decision-cache helpers and batched LLM pair-judge runner."""

from __future__ import annotations
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING
from hermes_ai import PairJudgeResponse, ThreadAssignmentResponse
from hermes_db.enums import ClusterDecisionKind
from hermes_db.models.events.cluster_decision import ClusterDecision
from hermes_db.services import ClusterDecisionEntry, ClusterDecisionService
from sqlalchemy.ext.asyncio import AsyncSession
from hermes_worker.jobs.errors import BudgetExhaustedError


if TYPE_CHECKING:
    from hermes_worker.jobs.context import JobContext
    from hermes_worker.jobs.stages.types import StageStats


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class JudgeItem[T]:
    pair_hash: str
    payload: T
    cacheable: bool = True


@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    decision: ClusterDecisionKind
    confidence: float | None


@dataclass(frozen=True, slots=True)
class JudgeDecision:
    decision: ClusterDecisionKind
    confidence: float | None
    cached: bool
    cacheable: bool = True


@dataclass(frozen=True, slots=True)
class JudgeResult:
    decisions: dict[str, JudgeDecision]
    failed: frozenset[str]
    deferred: frozenset[str]
    attempted: int

    def decision(self, pair_hash: str) -> JudgeDecision | None:
        return self.decisions.get(pair_hash)

    def cache_entries(
        self,
        *,
        model: str | None,
        prompt_version: str,
    ) -> list[ClusterDecisionEntry]:
        return [
            ClusterDecisionEntry(
                pair_hash=pair_hash,
                decision=decision.decision,
                confidence=decision.confidence,
                model=model,
                prompt_version=prompt_version,
            )
            for pair_hash, decision in self.decisions.items()
            if decision.cacheable and not decision.cached
        ]


async def load_cached_decisions(
    session: AsyncSession,
    pair_hashes: Sequence[str],
) -> dict[str, ClusterDecision]:
    return await ClusterDecisionService(session).get_many(pair_hashes)


async def save_cached_decisions(
    session: AsyncSession,
    entries: Sequence[ClusterDecisionEntry],
) -> None:
    if entries:
        await ClusterDecisionService(session).save_many(entries)


def parse_pair_decisions(
    response: PairJudgeResponse,
) -> dict[int, JudgeVerdict]:
    return {
        decision.index: JudgeVerdict(
            decision=ClusterDecisionKind(decision.decision.value),
            confidence=decision.confidence,
        )
        for decision in response.decisions
    }


def parse_thread_decisions(
    response: ThreadAssignmentResponse,
) -> dict[int, JudgeVerdict]:
    return {
        decision.index: JudgeVerdict(
            decision=ClusterDecisionKind(decision.decision.value),
            confidence=decision.confidence,
        )
        for decision in response.decisions
    }


async def judge_pairs[T, I, R](
    ctx: JobContext,
    *,
    items: Sequence[JudgeItem[T]],
    to_input: Callable[[int, T], I],
    call: Callable[[Sequence[I]], Awaitable[R | None]],
    parse: Callable[[R], Mapping[int, JudgeVerdict]],
    limit: int,
    batch_size: int,
    stats: StageStats,
    cached_decisions: Mapping[str, ClusterDecision] | None = None,
) -> JudgeResult:
    decisions: dict[str, JudgeDecision] = {}
    failed: set[str] = set()
    deferred: set[str] = set()
    attempted = 0
    if not items:
        return JudgeResult(
            decisions=decisions,
            failed=frozenset(),
            deferred=frozenset(),
            attempted=attempted,
        )

    cacheable_items = [item for item in items if item.cacheable]
    cached_by_hash = cached_decisions
    if cacheable_items and cached_by_hash is None:
        async with ctx.session_factory() as session:
            cached_by_hash = await load_cached_decisions(
                session,
                [item.pair_hash for item in cacheable_items],
            )

    uncached: list[JudgeItem[T]] = []
    for item in items:
        cached = (cached_by_hash or {}).get(item.pair_hash) if item.cacheable else None
        if cached is None:
            uncached.append(item)
            continue
        decisions[item.pair_hash] = JudgeDecision(
            decision=ClusterDecisionKind(cached.decision),
            confidence=cached.confidence,
            cached=True,
            cacheable=item.cacheable,
        )
        stats.add("judge_cached")

    allowed = uncached[: max(0, limit)]
    skipped = uncached[len(allowed) :]
    if skipped:
        deferred.update(item.pair_hash for item in skipped)
        stats.add("judge_deferred", len(skipped))

    budget_exhausted = False
    for batch in batched(allowed, batch_size, strict=False):
        if budget_exhausted:
            deferred.update(item.pair_hash for item in batch)
            stats.add("judge_deferred", len(batch))
            continue
        try:
            ctx.budget.reserve_llm_calls(1)
        except BudgetExhaustedError:
            budget_exhausted = True
            deferred.update(item.pair_hash for item in batch)
            stats.add("judge_deferred", len(batch))
            logger.warning("llm budget exhausted during pair judging.")
            continue

        attempted += len(batch)
        stats.add("judge_calls")
        inputs = [to_input(index, item.payload) for index, item in enumerate(batch)]
        response = await call(inputs)
        if response is None:
            stats.add("judge_failed")
            failed.update(item.pair_hash for item in batch)
            continue

        verdicts = parse(response)
        for index, item in enumerate(batch):
            verdict = verdicts.get(index)
            if verdict is None:
                stats.add("judge_missing")
                failed.add(item.pair_hash)
                continue
            decisions[item.pair_hash] = JudgeDecision(
                decision=verdict.decision,
                confidence=verdict.confidence,
                cached=False,
                cacheable=item.cacheable,
            )
            stats.add(f"decision_{verdict.decision.value.lower()}")

    return JudgeResult(
        decisions=decisions,
        failed=frozenset(failed),
        deferred=frozenset(deferred),
        attempted=attempted,
    )
