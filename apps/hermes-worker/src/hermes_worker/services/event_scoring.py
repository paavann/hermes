from __future__ import annotations
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from hermes_db.enums import (
    ArticleType,
    CredibilityTier,
    ImpactLevel,
    SelectionTier,
    VerificationStatus,
)
from hermes_db.queries.events import (
    EventAssessment,
    EventState,
    MemberSignal,
    membership,
    read,
    write,
)
from hermes_db.utils.datetime import ensure_utc
from sqlalchemy.ext.asyncio import AsyncSession


SCORE_VERSION = "score-v2"
STRENGTH_WEIGHT = 0.40
IMPACT_WEIGHT = 0.30
VERIFY_WEIGHT = 0.15
QUALITY_WEIGHT = 0.15

SCORING_CREDIBILITY: dict[CredibilityTier, float] = {
    CredibilityTier.TIER_1: 3.0,
    CredibilityTier.TIER_2: 2.0,
    CredibilityTier.TIER_3: 1.0,
    CredibilityTier.TIER_4: 1.0,
}
IMPACT_VALUE: dict[ImpactLevel, float] = {
    ImpactLevel.CRITICAL: 1.0,
    ImpactLevel.MAJOR: 0.8,
    ImpactLevel.MODERATE: 0.55,
    ImpactLevel.MINOR: 0.3,
}
VERIFY_VALUE: dict[VerificationStatus, float] = {
    VerificationStatus.CONFIRMED: 1.0,
    VerificationStatus.CORROBORATED: 0.85,
    VerificationStatus.SINGLE_SOURCE: 0.75,
    VerificationStatus.CONFLICTING: 0.5,
    VerificationStatus.UNVERIFIED: 0.0,
}
HALF_LIFE_HOURS: dict[ImpactLevel, float] = {
    ImpactLevel.CRITICAL: 72.0,
    ImpactLevel.MAJOR: 54.0,
    ImpactLevel.MODERATE: 36.0,
    ImpactLevel.MINOR: 24.0,
}
HALF_LIFE_DEFAULT_HOURS = 36.0

PRIMARY_THRESHOLD = 50.0
FILLER_THRESHOLD = 22.0
HYSTERESIS = 5.0
SINGLE_SOURCE_CAP = 65.0
BREAKING_MAX_AGE_HOURS = 2.0
BREAKING_MIN_SCORE = 35.0


@dataclass(frozen=True, slots=True)
class ScoreResult:
    score: float
    base: float
    strength: float
    impact: float
    verify: float
    quality: float
    freshness: float
    age_hours: float
    half_life_hours: float
    capped: bool
    breaking_override: bool
    breakdown: dict[str, object]


def _component(value: float, weight: float) -> dict[str, object]:
    return {
        "value": round(value, 4),
        "weight": weight,
        "contribution": round(value * weight, 4),
    }


def _family_credibility(members: Sequence[MemberSignal]) -> list[float]:
    best: dict[str, float] = {}
    for member in members:
        key = (
            f"family:{member.family_id}"
            if member.family_id is not None
            else f"article:{member.article_id}"
        )
        value = SCORING_CREDIBILITY.get(
            member.source_credibility or CredibilityTier.TIER_4,
            SCORING_CREDIBILITY[CredibilityTier.TIER_4],
        )
        current = best.get(key)
        if current is None or value > current:
            best[key] = value
    return list(best.values())


def compute_score(
    *,
    members: Sequence[MemberSignal],
    impact: ImpactLevel,
    verification: VerificationStatus,
    latest_published_at: datetime | None,
    event_time: datetime | None,
    now: datetime,
) -> ScoreResult:
    """Compute the single explainable importance score from event signals."""
    half_life = HALF_LIFE_HOURS.get(impact, HALF_LIFE_DEFAULT_HOURS)
    impact_value = IMPACT_VALUE.get(impact, 0.0)
    verify_value = VERIFY_VALUE.get(verification, 0.0)
    if not members:
        return ScoreResult(
            score=0.0,
            base=0.0,
            strength=0.0,
            impact=impact_value,
            verify=verify_value,
            quality=0.5,
            freshness=0.0,
            age_hours=0.0,
            half_life_hours=half_life,
            capped=False,
            breaking_override=False,
            breakdown={
                "version": SCORE_VERSION,
                "score": 0.0,
                "base": 0.0,
                "reason": "no_members",
            },
        )

    family_values = _family_credibility(members)
    strength = min(1.0, sum(family_values) / 9.0)
    specificity = max((member.specificity or 3) for member in members)
    consequence = max((member.consequence or 3) for member in members)
    quality = min(
        1.0,
        max(0.5, 1.0 - 0.15 * (5 - specificity) - 0.10 * (5 - consequence)),
    )
    base = 100.0 * (
        STRENGTH_WEIGHT * strength
        + IMPACT_WEIGHT * impact_value
        + VERIFY_WEIGHT * verify_value
        + QUALITY_WEIGHT * quality
    )

    anchor = latest_published_at or event_time
    age_hours = (
        max(0.0, (ensure_utc(now) - ensure_utc(anchor)).total_seconds() / 3600.0)
        if anchor is not None
        else 0.0
    )
    freshness = math.exp(-age_hours / half_life)
    score = base * freshness

    capped = False
    if verification == VerificationStatus.SINGLE_SOURCE and score > SINGLE_SOURCE_CAP:
        score = SINGLE_SOURCE_CAP
        capped = True

    breaking = (
        age_hours <= BREAKING_MAX_AGE_HOURS
        and impact in {ImpactLevel.CRITICAL, ImpactLevel.MAJOR}
        and any(member.article_type == ArticleType.BREAKING for member in members)
        and score >= BREAKING_MIN_SCORE
    )

    score = round(score, 2)
    breakdown: dict[str, object] = {
        "version": SCORE_VERSION,
        "score": score,
        "base": round(base, 4),
        "strength": _component(strength, STRENGTH_WEIGHT),
        "impact": _component(impact_value, IMPACT_WEIGHT),
        "verify": _component(verify_value, VERIFY_WEIGHT),
        "quality": _component(quality, QUALITY_WEIGHT),
        "age_hours": round(age_hours, 3),
        "half_life_hours": half_life,
        "freshness": round(freshness, 4),
        "capped": capped,
        "breaking_override": breaking,
        "family_count": len(family_values),
    }
    return ScoreResult(
        score=score,
        base=round(base, 4),
        strength=strength,
        impact=impact_value,
        verify=verify_value,
        quality=quality,
        freshness=freshness,
        age_hours=age_hours,
        half_life_hours=half_life,
        capped=capped,
        breaking_override=breaking,
        breakdown=breakdown,
    )


def select_tier(
    score: float,
    *,
    previous: SelectionTier | None,
    breaking_override: bool = False,
) -> tuple[SelectionTier, str]:
    """Map a score to a tier, demoting only outside a +/-5 hysteresis band."""
    if breaking_override:
        return SelectionTier.PRIMARY, "breaking_override"

    if previous == SelectionTier.PRIMARY:
        if score >= PRIMARY_THRESHOLD - HYSTERESIS:
            return SelectionTier.PRIMARY, "primary_held"
        if score >= FILLER_THRESHOLD - HYSTERESIS:
            return SelectionTier.FILLER, "demoted_from_primary"
        return SelectionTier.DROP, "dropped_from_primary"

    if previous == SelectionTier.FILLER:
        if score >= PRIMARY_THRESHOLD:
            return SelectionTier.PRIMARY, "promoted_to_primary"
        if score >= FILLER_THRESHOLD - HYSTERESIS:
            return SelectionTier.FILLER, "filler_held"
        return SelectionTier.DROP, "dropped_from_filler"

    if previous == SelectionTier.DROP:
        if score >= PRIMARY_THRESHOLD:
            return SelectionTier.PRIMARY, "promoted_to_primary"
        if score >= FILLER_THRESHOLD + HYSTERESIS:
            return SelectionTier.FILLER, "promoted_to_filler"
        return SelectionTier.DROP, "drop_held"

    if score >= PRIMARY_THRESHOLD:
        return SelectionTier.PRIMARY, "initial_primary"
    if score >= FILLER_THRESHOLD:
        return SelectionTier.FILLER, "initial_filler"
    return SelectionTier.DROP, "initial_drop"


async def rescore_page(
    session: AsyncSession,
    states: Sequence[EventState],
    now: datetime,
) -> list[ScoreResult]:
    if not states:
        return []
    signals_by_event = await membership.member_signals(
        session,
        [state.id for state in states],
    )
    results: list[ScoreResult] = []
    assessments: list[EventAssessment] = []
    for state in states:
        result = compute_score(
            members=signals_by_event.get(state.id, ()),
            impact=state.impact_level,
            verification=state.verification_status,
            latest_published_at=state.latest_published_at,
            event_time=state.event_time,
            now=now,
        )
        tier, reason = select_tier(
            result.score,
            previous=state.selection_tier,
            breaking_override=result.breaking_override,
        )
        results.append(result)
        assessments.append(
            EventAssessment(
                event_id=state.id,
                importance_score=result.score,
                score_breakdown=result.breakdown,
                selection_tier=tier,
                selection_reason=reason,
            )
        )

    await write.write_event_assessments(
        session,
        assessments,
        score_version=SCORE_VERSION,
        now=now,
    )
    return results


async def rescore(
    session: AsyncSession,
    event_id: uuid.UUID,
    *,
    now: datetime,
) -> ScoreResult | None:
    """Recompute and persist importance score and tier for a single event."""
    state = await read.get_event_state(session, event_id)
    if state is None:
        return None
    results = await rescore_page(session, [state], now=now)
    return results[0]
