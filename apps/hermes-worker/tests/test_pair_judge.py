"""Unit tests for the shared pair-judge runner and decision cache helpers."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai import (
    PairDecision,
    PairJudgeResponse,
    PairJudgment,
    ThreadAssignment,
    ThreadAssignmentResponse,
    ThreadDecision,
)
from hermes_db.enums import ClusterDecisionKind
from hermes_db.services import ClusterDecisionEntry
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.types import StageStats
from hermes_worker.services.pair_judge import (
    JudgeItem,
    judge_pairs,
    load_cached_decisions,
    parse_pair_decisions,
    parse_thread_decisions,
    save_cached_decisions,
)


def _ctx(*, max_calls: int = 10) -> JobContext:
    session = AsyncMock()
    session_cm = AsyncMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    return JobContext(
        settings=Settings(_env_file=None, DB_PASSWORD="pass"),
        engine=MagicMock(),
        session_factory=MagicMock(return_value=session_cm),
        identity=WorkerId(hostname="host", pid=1),
        budget=LlmBudget(max_llm_calls=max_calls),
    )


def _response(
    decisions: list[tuple[int, PairDecision, float]],
) -> PairJudgeResponse:
    return PairJudgeResponse(
        decisions=[
            PairJudgment(index=index, decision=decision, confidence=confidence)
            for index, decision, confidence in decisions
        ]
    )


def test_parse_pair_decisions_maps_index_and_kind() -> None:
    response = _response([(1, PairDecision.SAME, 0.9)])

    parsed = parse_pair_decisions(response)

    assert parsed[1].decision is ClusterDecisionKind.SAME
    assert parsed[1].confidence == 0.9


def test_parse_thread_decisions_maps_index_and_kind() -> None:
    response = ThreadAssignmentResponse(
        decisions=[
            ThreadAssignment(
                index=2,
                decision=ThreadDecision.DIFFERENT,
                confidence=0.7,
            )
        ]
    )

    parsed = parse_thread_decisions(response)

    assert parsed[2].decision is ClusterDecisionKind.DIFFERENT
    assert parsed[2].confidence == 0.7


def test_cached_decisions_are_reused_without_llm_calls() -> None:
    ctx = _ctx()
    cached_decision = MagicMock(
        decision=ClusterDecisionKind.DIFFERENT,
        confidence=0.8,
    )
    items = [
        JudgeItem(pair_hash="cached", payload="a"),
        JudgeItem(pair_hash="new", payload="b"),
    ]
    call = AsyncMock(return_value=_response([(0, PairDecision.SAME, 0.75)]))
    stats = StageStats()

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={"cached": cached_decision}),
    ) as loader:
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=items,
                to_input=lambda index, payload: f"{index}:{payload}",
                call=call,
                parse=parse_pair_decisions,
                limit=10,
                batch_size=10,
                stats=stats,
            )
        )

    loader.assert_awaited_once()
    assert loader.await_args.args[1] == ["cached", "new"]
    call.assert_awaited_once_with(["0:b"])
    assert ctx.budget.used_llm_calls == 1
    cached = result.decision("cached")
    assert cached is not None
    assert cached.cached is True
    assert cached.decision is ClusterDecisionKind.DIFFERENT
    fresh = result.decision("new")
    assert fresh is not None
    assert fresh.cached is False
    assert stats.counters["judge_cached"] == 1
    assert stats.counters["judge_calls"] == 1
    assert stats.counters["decision_same"] == 1
    entries = result.cache_entries(model="m", prompt_version="v1")
    assert entries == [
        ClusterDecisionEntry(
            pair_hash="new",
            decision=ClusterDecisionKind.SAME,
            confidence=0.75,
            model="m",
            prompt_version="v1",
        )
    ]


def test_preloaded_cached_decisions_skip_cache_read() -> None:
    ctx = _ctx()
    cached_decision = MagicMock(
        decision=ClusterDecisionKind.SAME,
        confidence=0.8,
    )
    stats = StageStats()

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={}),
    ) as loader:
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=[JudgeItem(pair_hash="cached", payload="a")],
                to_input=lambda index, payload: payload,
                call=AsyncMock(),
                parse=parse_pair_decisions,
                limit=10,
                batch_size=10,
                stats=stats,
                cached_decisions={"cached": cached_decision},
            )
        )

    loader.assert_not_awaited()
    assert result.decision("cached") is not None
    assert stats.counters == {"judge_cached": 1}


def test_batches_map_indexed_responses_and_reserve_budget() -> None:
    ctx = _ctx()
    items = [JudgeItem(pair_hash=f"h{index}", payload=index) for index in range(3)]
    call = AsyncMock(
        side_effect=[
            _response([(0, PairDecision.SAME, 0.9), (1, PairDecision.DIFFERENT, 0.7)]),
            _response([(0, PairDecision.DIFFERENT, 0.6)]),
        ]
    )
    stats = StageStats()

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={}),
    ):
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=items,
                to_input=lambda index, payload: (index, payload),
                call=call,
                parse=parse_pair_decisions,
                limit=10,
                batch_size=2,
                stats=stats,
            )
        )

    assert call.await_count == 2
    assert call.await_args_list[0].args[0] == [(0, 0), (1, 1)]
    assert call.await_args_list[1].args[0] == [(0, 2)]
    assert ctx.budget.used_llm_calls == 2
    assert result.attempted == 3
    assert result.decision("h0").decision is ClusterDecisionKind.SAME
    assert result.decision("h1").decision is ClusterDecisionKind.DIFFERENT
    assert result.decision("h2").decision is ClusterDecisionKind.DIFFERENT
    assert stats.counters["judge_calls"] == 2
    assert stats.counters["decision_same"] == 1
    assert stats.counters["decision_different"] == 2


def test_failed_and_missing_responses_are_reported_without_decisions() -> None:
    ctx = _ctx()
    items = [
        JudgeItem(pair_hash="failed-1", payload="a"),
        JudgeItem(pair_hash="failed-2", payload="b"),
        JudgeItem(pair_hash="missing", payload="c"),
        JudgeItem(pair_hash="decided", payload="d"),
    ]
    call = AsyncMock(
        side_effect=[
            None,
            _response([(1, PairDecision.SAME, 0.8)]),
        ]
    )
    stats = StageStats()

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={}),
    ):
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=items,
                to_input=lambda index, payload: payload,
                call=call,
                parse=parse_pair_decisions,
                limit=10,
                batch_size=2,
                stats=stats,
            )
        )

    assert result.decision("failed-1") is None
    assert result.decision("failed-2") is None
    assert result.decision("missing") is None
    assert result.decision("decided") is not None
    assert result.failed == frozenset({"failed-1", "failed-2", "missing"})
    assert stats.counters["judge_failed"] == 1
    assert stats.counters["judge_missing"] == 1
    assert stats.counters["judge_calls"] == 2


def test_per_stage_limit_defers_remaining_items() -> None:
    ctx = _ctx()
    items = [JudgeItem(pair_hash=f"h{index}", payload=index) for index in range(3)]
    call = AsyncMock(return_value=_response([(0, PairDecision.SAME, 0.9)]))
    stats = StageStats()

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={}),
    ):
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=items,
                to_input=lambda index, payload: payload,
                call=call,
                parse=parse_pair_decisions,
                limit=2,
                batch_size=1,
                stats=stats,
            )
        )

    assert result.decision("h0") is not None
    assert result.decision("h1") is not None
    assert result.decision("h2") is None
    assert result.deferred == frozenset({"h2"})
    assert result.attempted == 2
    assert stats.counters["judge_deferred"] == 1
    assert ctx.budget.used_llm_calls == 2


def test_global_budget_exhaustion_defers_remaining_batches() -> None:
    ctx = _ctx(max_calls=1)
    items = [JudgeItem(pair_hash=f"h{index}", payload=index) for index in range(3)]
    call = AsyncMock(return_value=_response([(0, PairDecision.SAME, 0.9)]))
    stats = StageStats()

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={}),
    ):
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=items,
                to_input=lambda index, payload: payload,
                call=call,
                parse=parse_pair_decisions,
                limit=10,
                batch_size=1,
                stats=stats,
            )
        )

    assert call.await_count == 1
    assert result.decision("h0") is not None
    assert result.decision("h1") is None
    assert result.decision("h2") is None
    assert result.deferred == frozenset({"h1", "h2"})
    assert result.attempted == 1
    assert stats.counters["judge_deferred"] == 2


def test_non_cacheable_items_skip_cache_read_and_write() -> None:
    ctx = _ctx()
    items = [
        JudgeItem(pair_hash="provisional", payload="a", cacheable=False),
        JudgeItem(pair_hash="existing", payload="b"),
    ]
    call = AsyncMock(
        return_value=_response(
            [
                (0, PairDecision.SAME, 0.9),
                (1, PairDecision.DIFFERENT, 0.6),
            ]
        )
    )

    with patch(
        "hermes_worker.services.pair_judge.load_cached_decisions",
        new=AsyncMock(return_value={}),
    ) as loader:
        result = asyncio.run(
            judge_pairs(
                ctx,
                items=items,
                to_input=lambda index, payload: payload,
                call=call,
                parse=parse_pair_decisions,
                limit=10,
                batch_size=10,
                stats=StageStats(),
            )
        )

    loader.assert_awaited_once()
    assert loader.await_args.args[1] == ["existing"]
    entries = result.cache_entries(model="m", prompt_version="v1")
    assert [entry["pair_hash"] for entry in entries] == ["existing"]


def test_load_and_save_cached_decisions_skip_empty_save() -> None:
    session = AsyncMock()
    service = MagicMock()
    service.get_many = AsyncMock(return_value={})
    service.save_many = AsyncMock()

    with patch(
        "hermes_worker.services.pair_judge.ClusterDecisionService",
        return_value=service,
    ):
        assert asyncio.run(load_cached_decisions(session, ["hash"])) == {}
        asyncio.run(save_cached_decisions(session, []))
        entries: list[ClusterDecisionEntry] = [
            {
                "pair_hash": "hash",
                "decision": ClusterDecisionKind.SAME,
                "confidence": 0.9,
                "model": "m",
                "prompt_version": "v1",
            }
        ]
        asyncio.run(save_cached_decisions(session, entries))

    service.get_many.assert_awaited_once_with(["hash"])
    service.save_many.assert_awaited_once_with(entries)
