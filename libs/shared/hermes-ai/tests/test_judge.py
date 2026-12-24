"""Tests for PairJudge article and event-merge judging."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from hermes_ai import (
    PAIR_JUDGE_PROMPT_VERSION,
    PAIR_MERGE_PROMPT_VERSION,
    OccurrenceGroupAssignment,
    OccurrenceGroupingResponse,
    OccurrenceGroupInput,
    PairDecision,
    PairJudge,
    PairJudgeInput,
    PairJudgeResponse,
    PairJudgment,
    PairSide,
)
from hermes_ai.exceptions import SchemaValidationError
from hermes_ai.extractors.judge import (
    build_occurrence_payload,
    build_pair_payload,
)


def _side(
    headline: str,
    *,
    location: str,
    category: str,
    actors: list[str] | None = None,
) -> PairSide:
    return PairSide(
        headline=headline,
        summary=f"{headline} summary.",
        entities=["Office for National Statistics"],
        actors=actors or [],
        location=location,
        occurred_at="2026-11-26T10:15:00+00:00",
        category=category,
    )


def test_build_pair_payload_includes_actors_only_when_present() -> None:
    payload = json.loads(
        build_pair_payload(
            [
                PairJudgeInput(
                    index=0,
                    left=_side(
                        "UK net migration falls to 77,000",
                        location="UK",
                        category="POLITICS",
                        actors=[
                            "Office for National Statistics (ORGANIZATION/ACTOR/GB)"
                        ],
                    ),
                    right=_side(
                        "International net migration 77,000 in UK",
                        location="UK",
                        category="POLITICS",
                    ),
                )
            ]
        )
    )
    assert payload[0]["left"]["actors"] == [
        "Office for National Statistics (ORGANIZATION/ACTOR/GB)"
    ]
    assert "actors" not in payload[0]["right"]


def test_decide_merge_uses_merge_v1_prompt_and_filters_unknown_indexes() -> None:
    fake_llm = MagicMock()
    fake_llm.model_for.return_value = "mistral/merge"
    fake_llm.complete_json = AsyncMock(
        return_value=PairJudgeResponse(
            decisions=[
                PairJudgment(
                    index=0,
                    decision=" same ",  # type: ignore[arg-type]
                    confidence=0.94,
                ),
                PairJudgment(
                    index=42,
                    decision=PairDecision.DIFFERENT,
                    confidence=0.9,
                ),
            ]
        )
    )

    judge = PairJudge(fake_llm)
    assert judge.prompt_version == PAIR_JUDGE_PROMPT_VERSION
    assert judge.merge_prompt_version == PAIR_MERGE_PROMPT_VERSION
    assert judge.merge_prompt_version == "merge-v2"
    assert judge.consolidate_prompt_version == "consolidate-v1"

    response = asyncio.run(
        judge.decide_merge(
            [
                PairJudgeInput(
                    index=0,
                    left=_side(
                        "Zeeshan Ali set to board China's Tiangong station",
                        location="China",
                        category="SCIENCE",
                    ),
                    right=_side(
                        "Zeeshan Ali boards China's space station",
                        location="China",
                        category="TECHNOLOGY",
                    ),
                )
            ]
        )
    )

    assert response is not None
    assert len(response.decisions) == 1
    assert response.decisions[0].decision == PairDecision.SAME
    call_kwargs = fake_llm.complete_json.await_args.kwargs
    assert call_kwargs["task"] == "judge"
    assert "duplicate-event reconciliation judge" in call_kwargs["sys_prompt"]


def test_consolidate_uses_consolidate_v1_prompt_and_filters_unknown_indexes() -> None:
    fake_llm = MagicMock()
    fake_llm.model_for.return_value = "mistral/consolidate"
    fake_llm.complete_json = AsyncMock(
        return_value=OccurrenceGroupingResponse(
            assignments=[
                OccurrenceGroupAssignment(index=0, occurrence=0, confidence=0.93),
                OccurrenceGroupAssignment(index=42, occurrence=0, confidence=0.9),
            ]
        )
    )
    judge = PairJudge(fake_llm)

    response = asyncio.run(
        judge.consolidate(
            [
                OccurrenceGroupInput(
                    index=0,
                    event=_side(
                        "Nvidia CEO to testify at Senate hearing",
                        location="Washington",
                        category="TECHNOLOGY",
                    ),
                ),
                OccurrenceGroupInput(
                    index=1,
                    event=_side(
                        "Nvidia CEO testifies before Senate panel",
                        location="Washington",
                        category="TECHNOLOGY",
                    ),
                ),
            ]
        )
    )

    assert response is not None
    assert [assignment.index for assignment in response.assignments] == [0]
    assert response.assignments[0].occurrence == 0
    call_kwargs = fake_llm.complete_json.await_args.kwargs
    assert call_kwargs["task"] == "judge"
    assert call_kwargs["schema_name"] == "occurrence_groups"
    assert "occurrence consolidator" in call_kwargs["sys_prompt"]


def test_consolidate_empty_input_skips_llm() -> None:
    fake_llm = MagicMock()
    fake_llm.complete_json = AsyncMock()
    judge = PairJudge(fake_llm)

    response = asyncio.run(judge.consolidate([]))

    assert response is not None
    assert response.assignments == []
    fake_llm.complete_json.assert_not_awaited()


def test_build_occurrence_payload_indexes_events() -> None:
    payload = json.loads(
        build_occurrence_payload(
            [
                OccurrenceGroupInput(
                    index=0,
                    event=_side(
                        "Singapore charges man in spy case",
                        location="Singapore",
                        category="POLITICS",
                        actors=["Ministry of Law (ORGANIZATION/ACTOR/SG)"],
                    ),
                )
            ]
        )
    )

    assert payload[0]["index"] == 0
    assert payload[0]["event"]["location"] == "Singapore"
    assert payload[0]["event"]["actors"] == ["Ministry of Law (ORGANIZATION/ACTOR/SG)"]


def test_decide_merge_returns_none_on_schema_error() -> None:
    fake_llm = MagicMock()
    fake_llm.complete_json = AsyncMock(side_effect=SchemaValidationError("bad json"))
    judge = PairJudge(fake_llm)

    response = asyncio.run(
        judge.decide_merge(
            [
                PairJudgeInput(
                    index=0,
                    left=_side("A", location="UK", category="POLITICS"),
                    right=_side("B", location="UK", category="POLITICS"),
                )
            ]
        )
    )
    assert response is None
