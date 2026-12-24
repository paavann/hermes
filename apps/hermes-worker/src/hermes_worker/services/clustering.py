"""Pure clustering planner and article/event projections."""

from __future__ import annotations
import uuid
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from hermes_ai import PairSide
from hermes_db.enums import (
    AssignmentMethod,
    ClusterDecisionKind,
    EventScope,
    ImpactLevel,
)
from hermes_db.queries.events import AssignableArticle, EventCandidate
from hermes_db.queries.events.assignment import article_country
from hermes_worker.services.pair_score import (
    AUTO_ATTACH_THRESHOLD,
    LLM_BAND_THRESHOLD,
    GeoLocation,
    PairScore,
    article_entities,
    score_pair,
)


if TYPE_CHECKING:
    from hermes_worker.services.pair_judge import JudgeDecision


MAX_JUDGED_PAIRS_PER_ARTICLE = 5

type PairKey = tuple[uuid.UUID, uuid.UUID]


@dataclass(frozen=True, slots=True)
class Match:
    article: AssignableArticle
    candidate: EventCandidate
    score: PairScore
    method: AssignmentMethod
    confidence: float

    @property
    def score_breakdown(self) -> dict[str, object]:
        return {"band": self.score.band, **self.score.components}


@dataclass(frozen=True, slots=True)
class GrayPair:
    article: AssignableArticle
    candidate: EventCandidate
    score: PairScore

    @property
    def key(self) -> PairKey:
        return (self.article.id, self.candidate.id)


@dataclass(frozen=True, slots=True)
class EventMatchResult:
    matches: tuple[Match, ...]
    gray_pairs: tuple[GrayPair, ...]
    unmatched: tuple[AssignableArticle, ...]


@dataclass(frozen=True, slots=True)
class ResolvedMatches:
    matches: tuple[Match, ...]
    unmatched: tuple[AssignableArticle, ...]
    deferred: tuple[AssignableArticle, ...]


@dataclass(frozen=True, slots=True)
class NewCluster:
    seed: AssignableArticle
    members: tuple[Match, ...] = ()


@dataclass(frozen=True, slots=True)
class ClusterResult:
    clusters: tuple[NewCluster, ...]
    gray_pairs: tuple[GrayPair, ...]


def headline(article: AssignableArticle) -> str:
    text = " ".join(article.fact.split())
    if len(text) <= 120:
        return text
    return text[:117].rstrip() + "..."


def impact_level(severity: int | None) -> ImpactLevel:
    if severity is None:
        return ImpactLevel.MODERATE
    if severity >= 5:
        return ImpactLevel.CRITICAL
    if severity == 4:
        return ImpactLevel.MAJOR
    if severity == 3:
        return ImpactLevel.MODERATE
    return ImpactLevel.MINOR


def primary_location(
    article: AssignableArticle,
) -> tuple[str | None, str | None]:
    place = _article_place(article)
    if place is None:
        return None, None
    return place


def article_location(article: AssignableArticle) -> GeoLocation | None:
    place = _article_place(article)
    if place is None:
        return None
    return GeoLocation(name=place[0], country_code=place[1])


def merge_locations(
    existing: Sequence[dict[str, object]],
    incoming: Sequence[dict[str, object]],
) -> list[dict[str, object]]:
    merged: list[dict[str, object]] = []
    seen: set[str] = set()
    for location in [*existing, *incoming]:
        name = location.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        key = name.strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        code = location.get("country_code")
        merged.append(
            {
                "name": name.strip(),
                "country_code": (
                    code.upper() if isinstance(code, str) and len(code) == 2 else None
                ),
            }
        )
        if len(merged) == 3:
            break
    return merged


def member_locations(
    articles: Sequence[AssignableArticle],
) -> list[dict[str, object]]:
    merged: list[dict[str, object]] = []
    for article in articles:
        merged = merge_locations(merged, article.locations)
    if merged:
        return merged
    for article in articles:
        name, code = primary_location(article)
        if name:
            return [{"name": name, "country_code": code}]
    return []


def virtual_candidate(
    article: AssignableArticle,
    *,
    embedding_similarity: float = 0.0,
) -> EventCandidate:
    location_name, country_code = primary_location(article)
    locations = merge_locations((), article.locations)
    if not locations and location_name:
        locations = [{"name": location_name, "country_code": country_code}]
    return EventCandidate(
        id=article.id,
        ai_headline=headline(article),
        ai_summary=article.fact,
        category=article.category.value,
        scope=article.scope or EventScope.COUNTRY,
        event_time=article.effective_time,
        latest_published_at=article.published_at,
        country_code=country_code or article_country(article),
        latitude=None,
        longitude=None,
        member_hash=None,
        embedding_similarity=embedding_similarity,
        locations=tuple(locations),
        entities=article_entities(article),
        event_form=article.event_form,
    )


def article_side(article: AssignableArticle) -> PairSide:
    location_name, _country = primary_location(article)
    entities = [
        name.strip()
        for entity in article.entities
        if isinstance((name := entity.get("name")), str) and name.strip()
    ]
    occurred_at = article.effective_time
    return PairSide(
        headline=article.title[:500],
        fact=article.fact[:400],
        summary=None,
        entities=entities[:8],
        location=location_name,
        occurred_at=occurred_at.isoformat() if occurred_at is not None else None,
        category=article.category.value,
    )


def event_side(candidate: EventCandidate) -> PairSide:
    location_name: str | None = None
    for location in candidate.locations:
        name = location.get("name")
        if isinstance(name, str) and name.strip():
            location_name = name.strip()
            break
    occurred_at = candidate.event_time or candidate.latest_published_at
    return PairSide(
        headline=candidate.ai_headline[:500],
        fact=(candidate.ai_summary or "")[:400] or None,
        summary=candidate.ai_summary,
        entities=sorted(candidate.entities)[:8],
        location=location_name,
        occurred_at=occurred_at.isoformat() if occurred_at is not None else None,
        category=candidate.category,
    )


def score_candidates(
    article: AssignableArticle,
    candidates: Sequence[EventCandidate],
) -> list[tuple[EventCandidate, PairScore]]:
    location = article_location(article)
    scored = [
        (candidate, score)
        for candidate in candidates
        if (
            score := score_pair(
                article,
                candidate,
                article_location=location,
            )
        ).veto
        is None
    ]
    scored.sort(key=lambda item: item[1].score, reverse=True)
    return scored


def match_events(
    articles: Sequence[AssignableArticle],
    candidates: Mapping[uuid.UUID, Sequence[EventCandidate]],
) -> EventMatchResult:
    matches: list[Match] = []
    gray_pairs: list[GrayPair] = []
    unmatched: list[AssignableArticle] = []
    for article in articles:
        scored = score_candidates(article, candidates.get(article.id, ()))
        auto_match, gray = _auto_or_gray(article, scored)
        if auto_match is not None:
            matches.append(auto_match)
        elif gray:
            gray_pairs.extend(gray)
        else:
            unmatched.append(article)
    return EventMatchResult(
        matches=tuple(matches),
        gray_pairs=tuple(gray_pairs),
        unmatched=tuple(unmatched),
    )


def resolve_event_matches(
    matched: EventMatchResult,
    decisions: Mapping[PairKey, JudgeDecision],
    deferred_pairs: Set[PairKey] = frozenset(),
) -> ResolvedMatches:
    matches = list(matched.matches)
    unmatched = list(matched.unmatched)
    deferred: list[AssignableArticle] = []
    pairs_by_article: dict[uuid.UUID, list[GrayPair]] = {}
    for pair in matched.gray_pairs:
        pairs_by_article.setdefault(pair.article.id, []).append(pair)

    for article_id, pairs in pairs_by_article.items():
        article = pairs[0].article
        chosen = _pick_same_match(
            article,
            [(pair.candidate, pair.score) for pair in pairs],
            lambda candidate, aid=article_id: decisions.get((aid, candidate.id)),
        )
        if chosen is not None:
            matches.append(chosen)
        elif any(pair.key in deferred_pairs for pair in pairs):
            deferred.append(article)
        else:
            unmatched.append(article)
    return ResolvedMatches(
        matches=tuple(matches),
        unmatched=tuple(unmatched),
        deferred=tuple(deferred),
    )


def cluster_unmatched(
    articles: Sequence[AssignableArticle],
    similarities: Mapping[frozenset[uuid.UUID], float],
    same_pairs: Mapping[frozenset[uuid.UUID], JudgeDecision],
    *,
    collect_gray: bool,
) -> ClusterResult:
    ordered = sorted(_unique_articles(articles), key=_order_key)
    seeds: list[AssignableArticle] = []
    members: dict[uuid.UUID, list[Match]] = {}
    representatives: dict[uuid.UUID, EventCandidate] = {}
    gray_pairs: list[GrayPair] = []

    for article in ordered:
        candidates = [
            representatives[seed.id].model_copy(
                update={
                    "embedding_similarity": similarities.get(
                        frozenset({article.id, seed.id}),
                        0.0,
                    )
                }
            )
            for seed in seeds
        ]
        scored = score_candidates(article, candidates)
        auto_match, gray = _auto_or_gray(article, scored)
        if auto_match is not None:
            members[auto_match.candidate.id].append(auto_match)
            continue
        if gray:
            if collect_gray:
                gray_pairs.extend(gray)
                continue
            llm_match = _pick_same_match(
                article,
                scored,
                lambda candidate, aid=article.id: same_pairs.get(
                    frozenset({aid, candidate.id})
                ),
                min_score=LLM_BAND_THRESHOLD,
            )
            if llm_match is not None:
                members[llm_match.candidate.id].append(llm_match)
                continue
        seeds.append(article)
        members[article.id] = []
        representatives[article.id] = virtual_candidate(article)

    clusters = tuple(
        NewCluster(seed=seed, members=tuple(members[seed.id])) for seed in seeds
    )
    return ClusterResult(clusters=clusters, gray_pairs=tuple(gray_pairs))


def _auto_or_gray(
    article: AssignableArticle,
    scored: Sequence[tuple[EventCandidate, PairScore]],
) -> tuple[Match | None, tuple[GrayPair, ...]]:
    best = scored[0] if scored else None
    if best is None:
        return None, ()
    candidate, score = best
    if score.score >= AUTO_ATTACH_THRESHOLD:
        return (
            Match(
                article=article,
                candidate=candidate,
                score=score,
                method=AssignmentMethod.AUTO,
                confidence=score.score,
            ),
            (),
        )
    if score.score >= LLM_BAND_THRESHOLD:
        return (
            None,
            tuple(
                GrayPair(article=article, candidate=candidate, score=score)
                for candidate, score in scored
                if score.score >= LLM_BAND_THRESHOLD
            )[:MAX_JUDGED_PAIRS_PER_ARTICLE],
        )
    return None, ()


def _pick_same_match(
    article: AssignableArticle,
    scored: Sequence[tuple[EventCandidate, PairScore]],
    decision_for: Callable[[EventCandidate], JudgeDecision | None],
    *,
    min_score: float = 0.0,
) -> Match | None:
    for candidate, score in sorted(
        scored,
        key=lambda item: item[1].score,
        reverse=True,
    ):
        if score.score < min_score:
            continue
        decision = decision_for(candidate)
        if decision is None or decision.decision is not ClusterDecisionKind.SAME:
            continue
        return Match(
            article=article,
            candidate=candidate,
            score=score,
            method=AssignmentMethod.LLM,
            confidence=_confidence(score, decision.confidence),
        )
    return None


def _confidence(score: PairScore, confidence: float | None) -> float:
    if confidence is not None and confidence > 0.0:
        return confidence
    return score.score


def _order_key(article: AssignableArticle) -> tuple[bool, datetime, str]:
    moment = article.effective_time
    return (
        moment is None,
        moment or datetime.max.replace(tzinfo=UTC),
        str(article.id),
    )


def _unique_articles(
    articles: Sequence[AssignableArticle],
) -> list[AssignableArticle]:
    seen: set[uuid.UUID] = set()
    unique: list[AssignableArticle] = []
    for article in articles:
        if article.id in seen:
            continue
        seen.add(article.id)
        unique.append(article)
    return unique


def _article_place(
    article: AssignableArticle,
) -> tuple[str, str | None] | None:
    for location in article.locations:
        name = location.get("name")
        if isinstance(name, str) and name.strip():
            code = location.get("country_code")
            return (
                name.strip(),
                code.upper() if isinstance(code, str) and len(code) == 2 else None,
            )
    for entity in article.entities:
        if str(entity.get("kind", "")).strip().upper() != "LOCATION":
            continue
        name = entity.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip(), None
    return None
