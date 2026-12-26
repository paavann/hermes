"""Tests for the worker event scoring and selection-tier service."""

import asyncio
import math
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
import pytest
from hermes_db.enums import (
    ArticleType,
    CredibilityTier,
    ImpactLevel,
    SelectionTier,
    VerificationStatus,
)
from hermes_db.queries.events import EventAssessment, EventState, MemberAttributes
from hermes_worker.services.event_scoring import (
    SCORE_VERSION,
    compute_score,
    rescore,
    rescore_events,
    select_tier,
)


NOW = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)


def _member(
    *,
    article_id: uuid.UUID | None = None,
    family_id: uuid.UUID | None = None,
    credibility: CredibilityTier | None = CredibilityTier.TIER_1,
    article_type: ArticleType | None = ArticleType.DEVELOPMENT,
    consequence: int | None = 5,
    specificity: int | None = 5,
) -> MemberAttributes:
    return MemberAttributes(
        event_id=uuid.uuid4(),
        article_id=article_id or uuid.uuid4(),
        family_id=family_id,
        source_credibility=credibility,
        article_type=article_type,
        consequence=consequence,
        specificity=specificity,
    )


def _state(
    *,
    event_id: uuid.UUID | None = None,
    impact: ImpactLevel = ImpactLevel.MAJOR,
    verification: VerificationStatus = VerificationStatus.CORROBORATED,
    latest_published_at: datetime | None = None,
    event_time: datetime | None = None,
    selection_tier: SelectionTier = SelectionTier.PRIMARY,
) -> EventState:
    return EventState(
        id=event_id or uuid.uuid4(),
        impact_level=impact,
        verification_status=verification,
        latest_published_at=latest_published_at or NOW,
        event_time=event_time,
        selection_tier=selection_tier,
    )


def test_no_members_scores_zero() -> None:
    result = compute_score(
        members=(),
        impact=ImpactLevel.CRITICAL,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=NOW,
        event_time=NOW,
        now=NOW,
    )

    assert result.score == 0.0
    assert result.base == 0.0
    assert result.capped is False
    assert result.breaking_override is False
    assert result.breakdown["reason"] == "no_members"


def test_strength_counts_each_family_once_at_its_best_credibility() -> None:
    fam_a = uuid.uuid4()
    members = [
        _member(family_id=fam_a, credibility=CredibilityTier.TIER_3),
        _member(family_id=fam_a, credibility=CredibilityTier.TIER_1),
        _member(family_id=None, credibility=CredibilityTier.TIER_2),
    ]

    result = compute_score(
        members=members,
        impact=ImpactLevel.MODERATE,
        verification=VerificationStatus.CORROBORATED,
        latest_published_at=NOW,
        event_time=None,
        now=NOW,
    )

    assert result.strength == pytest.approx(5.0 / 9.0)
    assert result.breakdown["family_count"] == 2


def test_strength_is_capped_at_one() -> None:
    members = [
        _member(family_id=uuid.uuid4(), credibility=CredibilityTier.TIER_1)
        for _ in range(4)
    ]

    result = compute_score(
        members=members,
        impact=ImpactLevel.CRITICAL,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=NOW,
        event_time=None,
        now=NOW,
    )

    assert result.strength == 1.0


def test_base_combines_strength_impact_verification_and_quality() -> None:
    fam_a, fam_b = uuid.uuid4(), uuid.uuid4()
    members = [
        _member(
            family_id=fam_a,
            credibility=CredibilityTier.TIER_1,
            specificity=4,
            consequence=3,
        ),
        _member(
            family_id=fam_b,
            credibility=CredibilityTier.TIER_2,
            specificity=5,
            consequence=4,
        ),
    ]

    result = compute_score(
        members=members,
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=NOW,
        event_time=None,
        now=NOW,
    )

    expected_strength = 5.0 / 9.0
    expected_quality = 0.9
    expected_base = 100.0 * (
        0.40 * expected_strength
        + 0.30 * 0.8
        + 0.15 * 1.0
        + 0.15 * expected_quality
    )
    assert result.base == pytest.approx(expected_base, rel=1e-4)
    assert result.score == pytest.approx(expected_base, abs=0.01)


def test_freshness_decays_with_impact_specific_half_life() -> None:
    members = [
        _member(family_id=uuid.uuid4(), credibility=CredibilityTier.TIER_1)
        for _ in range(3)
    ]
    published_36h_ago = NOW - timedelta(hours=36)

    critical = compute_score(
        members=members,
        impact=ImpactLevel.CRITICAL,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=published_36h_ago,
        event_time=None,
        now=NOW,
    )
    major = compute_score(
        members=members,
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=published_36h_ago,
        event_time=None,
        now=NOW,
    )
    moderate = compute_score(
        members=members,
        impact=ImpactLevel.MODERATE,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=published_36h_ago,
        event_time=None,
        now=NOW,
    )
    minor = compute_score(
        members=members,
        impact=ImpactLevel.MINOR,
        verification=VerificationStatus.CONFIRMED,
        latest_published_at=published_36h_ago,
        event_time=None,
        now=NOW,
    )

    assert critical.half_life_hours == 72.0
    assert major.half_life_hours == 54.0
    assert moderate.half_life_hours == 36.0
    assert minor.half_life_hours == 24.0
    assert critical.freshness == pytest.approx(math.exp(-36.0 / 72.0))
    assert major.freshness == pytest.approx(math.exp(-36.0 / 54.0))
    assert moderate.freshness == pytest.approx(math.exp(-1.0))
    assert minor.freshness == pytest.approx(math.exp(-36.0 / 24.0))
    assert critical.score > major.score > moderate.score > minor.score


def test_single_source_is_capped() -> None:
    members = [
        _member(family_id=uuid.uuid4(), credibility=CredibilityTier.TIER_1)
        for _ in range(3)
    ]

    result = compute_score(
        members=members,
        impact=ImpactLevel.CRITICAL,
        verification=VerificationStatus.SINGLE_SOURCE,
        latest_published_at=NOW,
        event_time=None,
        now=NOW,
    )

    assert result.base > 65.0
    assert result.capped is True
    assert result.score == 65.0


def test_conflicting_verification_scores_lower_than_corroborated() -> None:
    members = [
        _member(family_id=uuid.uuid4(), credibility=CredibilityTier.TIER_1),
        _member(family_id=uuid.uuid4(), credibility=CredibilityTier.TIER_1),
    ]

    conflicting = compute_score(
        members=members,
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CONFLICTING,
        latest_published_at=NOW,
        event_time=None,
        now=NOW,
    )
    corroborated = compute_score(
        members=members,
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CORROBORATED,
        latest_published_at=NOW,
        event_time=None,
        now=NOW,
    )

    assert conflicting.score < corroborated.score


def test_breaking_override_requires_recent_breaking_major_story() -> None:
    breaking_member = _member(
        family_id=uuid.uuid4(),
        credibility=CredibilityTier.TIER_1,
        article_type=ArticleType.BREAKING,
    )
    news_member = _member(
        family_id=uuid.uuid4(),
        credibility=CredibilityTier.TIER_1,
        article_type=ArticleType.DEVELOPMENT,
    )

    qualified = compute_score(
        members=[breaking_member],
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CORROBORATED,
        latest_published_at=NOW - timedelta(hours=1),
        event_time=None,
        now=NOW,
    )
    too_old = compute_score(
        members=[breaking_member],
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CORROBORATED,
        latest_published_at=NOW - timedelta(hours=3),
        event_time=None,
        now=NOW,
    )
    minor_impact = compute_score(
        members=[breaking_member],
        impact=ImpactLevel.MINOR,
        verification=VerificationStatus.CORROBORATED,
        latest_published_at=NOW - timedelta(hours=1),
        event_time=None,
        now=NOW,
    )
    not_breaking = compute_score(
        members=[news_member],
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.CORROBORATED,
        latest_published_at=NOW - timedelta(hours=1),
        event_time=None,
        now=NOW,
    )
    low_score = compute_score(
        members=[
            _member(
                family_id=uuid.uuid4(),
                credibility=CredibilityTier.TIER_4,
                article_type=ArticleType.BREAKING,
                consequence=1,
                specificity=1,
            )
        ],
        impact=ImpactLevel.MAJOR,
        verification=VerificationStatus.UNVERIFIED,
        latest_published_at=NOW - timedelta(hours=1.9),
        event_time=None,
        now=NOW,
    )

    assert qualified.breaking_override is True
    assert too_old.breaking_override is False
    assert minor_impact.breaking_override is False
    assert not_breaking.breaking_override is False
    assert low_score.score < 35.0
    assert low_score.breaking_override is False


def test_quality_is_clamped_to_floor() -> None:
    members = [_member(family_id=uuid.uuid4(), specificity=1, consequence=1)]

    result = compute_score(
        members=members,
        impact=ImpactLevel.MINOR,
        verification=VerificationStatus.UNVERIFIED,
        latest_published_at=NOW.replace(tzinfo=None),
        event_time=None,
        now=NOW,
    )

    assert result.quality == 0.5


def test_select_tier_initial_assignment() -> None:
    assert select_tier(50.0, previous=None) == (
        SelectionTier.PRIMARY,
        "initial_primary",
    )
    assert select_tier(35.0, previous=None) == (
        SelectionTier.FILLER,
        "initial_filler",
    )
    assert select_tier(21.9, previous=None) == (
        SelectionTier.DROP,
        "initial_drop",
    )


def test_select_tier_breaking_override_promotes_to_primary() -> None:
    assert select_tier(
        35.0,
        previous=SelectionTier.DROP,
        breaking_override=True,
    ) == (SelectionTier.PRIMARY, "breaking_override")


def test_select_tier_hysteresis_holds_primary_within_band() -> None:
    assert select_tier(46.0, previous=SelectionTier.PRIMARY) == (
        SelectionTier.PRIMARY,
        "primary_held",
    )


def test_select_tier_hysteresis_demotes_primary_below_band() -> None:
    assert select_tier(44.0, previous=SelectionTier.PRIMARY) == (
        SelectionTier.FILLER,
        "demoted_from_primary",
    )
    assert select_tier(16.0, previous=SelectionTier.PRIMARY) == (
        SelectionTier.DROP,
        "dropped_from_primary",
    )


def test_select_tier_drop_promotes_filler_only_above_upper_band() -> None:
    assert select_tier(26.0, previous=SelectionTier.DROP) == (
        SelectionTier.DROP,
        "drop_held",
    )
    assert select_tier(27.0, previous=SelectionTier.DROP) == (
        SelectionTier.FILLER,
        "promoted_to_filler",
    )
    assert select_tier(50.0, previous=SelectionTier.DROP) == (
        SelectionTier.PRIMARY,
        "promoted_to_primary",
    )


def test_select_tier_filler_transitions() -> None:
    assert select_tier(50.0, previous=SelectionTier.FILLER) == (
        SelectionTier.PRIMARY,
        "promoted_to_primary",
    )
    assert select_tier(20.0, previous=SelectionTier.FILLER) == (
        SelectionTier.FILLER,
        "filler_held",
    )
    assert select_tier(16.9, previous=SelectionTier.FILLER) == (
        SelectionTier.DROP,
        "dropped_from_filler",
    )


def test_rescore_events_loads_member_attributes_and_writes_assessments() -> None:
    async def _run() -> None:
        session = object()
        state_one = _state(
            impact=ImpactLevel.CRITICAL,
            verification=VerificationStatus.CONFIRMED,
        )
        state_two = _state(
            impact=ImpactLevel.MINOR,
            verification=VerificationStatus.UNVERIFIED,
        )
        member = _member(family_id=uuid.uuid4(), credibility=CredibilityTier.TIER_1)

        with (
            patch(
                "hermes_worker.services.event_scoring.membership.member_attributes",
                new=AsyncMock(return_value={state_one.id: [member]}),
            ) as mock_attrs,
            patch(
                "hermes_worker.services.event_scoring.write.write_event_assessments",
                new=AsyncMock(),
            ) as mock_write,
        ):
            empty = await rescore_events(session, (), now=NOW)  # type: ignore[arg-type]
            assert empty == []
            mock_attrs.assert_not_awaited()
            mock_write.assert_not_awaited()

            results = await rescore_events(
                session,  # type: ignore[arg-type]
                [state_one, state_two],
                now=NOW,
            )

        assert len(results) == 2
        assert results[0].score > 0
        assert results[1].score == 0.0
        mock_attrs.assert_awaited_once_with(session, [state_one.id, state_two.id])
        mock_write.assert_awaited_once()
        written: list[EventAssessment] = mock_write.await_args.args[1]
        assert [item.event_id for item in written] == [state_one.id, state_two.id]
        assert mock_write.await_args.kwargs == {
            "score_version": SCORE_VERSION,
            "now": NOW,
        }

    asyncio.run(_run())


def test_rescore_loads_single_event_state_and_handles_missing() -> None:
    async def _run() -> None:
        session = object()
        missing_id = uuid.uuid4()
        present = _state()

        with (
            patch(
                "hermes_worker.services.event_scoring.read.get_event_state",
                new=AsyncMock(side_effect=[None, present]),
            ) as mock_get,
            patch(
                "hermes_worker.services.event_scoring.rescore_events",
                new=AsyncMock(return_value=["sentinel"]),
            ) as mock_events,
        ):
            assert await rescore(session, missing_id, now=NOW) is None  # type: ignore[arg-type]
            mock_events.assert_not_awaited()

            found = await rescore(session, present.id, now=NOW)  # type: ignore[arg-type]
            assert found == "sentinel"
            mock_events.assert_awaited_once_with(session, [present], now=NOW)
            assert mock_get.await_count == 2

    asyncio.run(_run())
