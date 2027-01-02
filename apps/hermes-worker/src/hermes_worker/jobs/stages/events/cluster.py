import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hermes_ai import (
    DEFAULT_CATEGORY_COLOR,
    PREDEFINED_CATEGORIES,
    PairJudgeInput,
)
from hermes_db.enums import (
    AssignmentMethod,
    ClusterDecisionKind,
    EventScope,
)
from hermes_db.models.events.cluster_decision import ClusterDecision
from hermes_db.queries.events import assignment, membership
from hermes_db.queries.events.assignment import AssignableArticle, EventSeed
from hermes_db.queries.events.membership import MemberAssignment
from hermes_db.services import ClusterDecisionEntry
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services.clustering import (
    EventMatchResult,
    GrayPair,
    NewCluster,
    PairKey,
    article_side,
    cluster_unmatched,
    event_side,
    headline,
    impact_level,
    match_events,
    member_locations,
    resolve_event_matches,
)
from hermes_worker.services.pair_hashes import cluster_pair_hash
from hermes_worker.services.pair_judge import (
    JudgeDecision,
    JudgeItem,
    judge_pairs,
    load_cached_decisions,
    parse_pair_decisions,
    save_cached_decisions,
)


@dataclass(frozen=True, slots=True)
class _JudgedGray:
    decisions: dict[PairKey, JudgeDecision]
    deferred: set[PairKey]
    attempted: int
    cache_entries: list[ClusterDecisionEntry]


class ClusterStage:
    name = StageName.CLUSTER

    async def run(self, ctx: JobContext) -> StageStats:
        settings = ctx.settings
        now = datetime.now(UTC)
        since = now - timedelta(days=settings.EVENT_CLUSTER_WINDOW_DAYS)
        stats = StageStats()

        async with ctx.session_factory() as session:
            articles, candidates_by_article = await assignment.load_clustering_batch(
                session,
                limit=settings.EVENT_CLUSTER_BATCH_SIZE,
                since=since,
                ann_limit=settings.EVENT_CLUSTER_ANN_LIMIT,
                country_limit=settings.EVENT_CLUSTER_COUNTRY_LIMIT,
                cap=settings.EVENT_CLUSTER_CANDIDATE_CAP,
            )
            if not articles:
                return stats
            stats.add("articles", len(articles))

            matched = match_events(articles, candidates_by_article)
            candidate_ids = list(
                dict.fromkeys(
                    [
                        *[article.id for article in matched.unmatched],
                        *[pair.article.id for pair in matched.gray_pairs],
                    ]
                )
            )
            similarities = (
                await assignment.get_batch_similarities(session, candidate_ids)
                if len(candidate_ids) >= 2
                else {}
            )
            cached_decisions: dict[str, ClusterDecision] = {}
            if matched.gray_pairs:
                prompt_version = ctx.require_ai().judge.prompt_version
                cached_decisions = await load_cached_decisions(
                    session,
                    [
                        _gray_pair_hash(pair, prompt_version)
                        for pair in matched.gray_pairs
                    ],
                )

        event_judge = await _judge_gray_pairs(
            ctx,
            matched.gray_pairs,
            limit=settings.EVENT_CLUSTER_LLM_PAIRS_PER_RUN,
            cacheable=True,
            stats=stats,
            cached_decisions=cached_decisions,
        )
        resolved = resolve_event_matches(
            matched,
            event_judge.decisions,
            event_judge.deferred,
        )

        clusters: tuple[NewCluster, ...] = ()
        if resolved.unmatched:
            clusters = await _cluster_unmatched_articles(
                ctx,
                resolved.unmatched,
                similarities=similarities,
                remaining_pairs=max(
                    0,
                    settings.EVENT_CLUSTER_LLM_PAIRS_PER_RUN - event_judge.attempted,
                ),
                stats=stats,
            )

        existing_event_ids = list(
            dict.fromkeys(match.candidate.id for match in resolved.matches)
        )
        seeds = [_event_seed(cluster, now) for cluster in clusters]
        assignments = [
            MemberAssignment(
                event_id=match.candidate.id,
                article_id=match.article.id,
                method=match.method,
                confidence=match.confidence,
                score_breakdown=match.score_breakdown,
                assigned_at=now,
            )
            for match in resolved.matches
        ]
        cache_entries = event_judge.cache_entries

        if assignments or seeds or cache_entries:
            async with ctx.session_factory() as session:
                try:
                    new_event_ids: list[uuid.UUID] = []
                    if seeds:
                        new_event_ids = await assignment.create_events(session, seeds)
                    for event_id, cluster in zip(new_event_ids, clusters, strict=True):
                        assignments.append(
                            MemberAssignment(
                                event_id=event_id,
                                article_id=cluster.seed.id,
                                method=AssignmentMethod.AUTO,
                                confidence=1.0,
                                score_breakdown={"band": "new_event"},
                                assigned_at=now,
                            )
                        )
                        for member in cluster.members:
                            assignments.append(
                                MemberAssignment(
                                    event_id=event_id,
                                    article_id=member.article.id,
                                    method=member.method,
                                    confidence=member.confidence,
                                    score_breakdown=member.score_breakdown,
                                    assigned_at=now,
                                )
                            )
                    if assignments:
                        await membership.assign_members(session, assignments)
                    affected_ids = list(
                        dict.fromkeys([*existing_event_ids, *new_event_ids])
                    )
                    if affected_ids:
                        await membership.recompute_many(
                            session,
                            affected_ids,
                            finalize=True,
                            now=now,
                        )
                    if cache_entries:
                        await save_cached_decisions(session, cache_entries)
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        matches = [
            *resolved.matches,
            *(member for cluster in clusters for member in cluster.members),
        ]
        attached_auto = sum(
            1 for match in matches if match.method is AssignmentMethod.AUTO
        )
        attached_llm = sum(
            1 for match in matches if match.method is AssignmentMethod.LLM
        )
        if attached_auto:
            stats.add("attached_auto", attached_auto)
        if attached_llm:
            stats.add("attached_llm", attached_llm)
        if clusters:
            stats.add("events_created", len(clusters))
        return stats


async def _judge_gray_pairs(
    ctx: JobContext,
    pairs: Sequence[GrayPair],
    limit: int,
    cacheable: bool,
    stats: StageStats,
    cached_decisions: Mapping[str, ClusterDecision] | None = None,
) -> _JudgedGray:
    if not pairs:
        return _JudgedGray(
            decisions={},
            deferred=set(),
            attempted=0,
            cache_entries=[],
        )

    judge = ctx.require_ai().judge
    prompt_version = judge.prompt_version
    pair_by_hash: dict[str, GrayPair] = {}
    items: list[JudgeItem[GrayPair]] = []
    for pair in pairs:
        pair_hash = _gray_pair_hash(pair, prompt_version)
        pair_by_hash[pair_hash] = pair
        items.append(
            JudgeItem(
                pair_hash=pair_hash,
                payload=pair,
                cacheable=cacheable,
            )
        )

    result = await judge_pairs(
        ctx,
        items=items,
        to_input=_pair_input,
        call=judge.decide,
        parse=parse_pair_decisions,
        limit=limit,
        batch_size=ctx.settings.EVENT_CLUSTER_JUDGE_BATCH_SIZE,
        stats=stats,
        cached_decisions=cached_decisions,
    )
    decisions = {
        pair_by_hash[pair_hash].key: decision
        for pair_hash, decision in result.decisions.items()
    }
    deferred = {pair_by_hash[pair_hash].key for pair_hash in result.deferred}
    cache_entries = (
        result.cache_entries(
            model=judge.model_name,
            prompt_version=prompt_version,
        )
        if cacheable
        else []
    )
    return _JudgedGray(
        decisions=decisions,
        deferred=deferred,
        attempted=result.attempted,
        cache_entries=cache_entries,
    )


async def _cluster_unmatched_articles(
    ctx: JobContext,
    unmatched: Sequence[AssignableArticle],
    *,
    similarities: Mapping[frozenset[uuid.UUID], float],
    remaining_pairs: int,
    stats: StageStats,
) -> tuple[NewCluster, ...]:
    first_pass = cluster_unmatched(
        unmatched,
        similarities,
        {},
        collect_gray=True,
    )
    if not first_pass.gray_pairs:
        return first_pass.clusters

    cluster_judge = await _judge_gray_pairs(
        ctx,
        first_pass.gray_pairs,
        limit=remaining_pairs,
        cacheable=False,
        stats=stats,
    )
    same_pairs = {
        frozenset(key): decision
        for key, decision in cluster_judge.decisions.items()
        if decision.decision is ClusterDecisionKind.SAME
    }
    deferred_ids = {
        article.id
        for article in resolve_event_matches(
            EventMatchResult(
                matches=(),
                gray_pairs=first_pass.gray_pairs,
                unmatched=(),
            ),
            cluster_judge.decisions,
            cluster_judge.deferred,
        ).deferred
    }
    eligible = [article for article in unmatched if article.id not in deferred_ids]
    if not eligible:
        return ()
    return cluster_unmatched(
        eligible,
        similarities,
        same_pairs,
        collect_gray=False,
    ).clusters


def _gray_pair_hash(pair: GrayPair, prompt_version: str) -> str:
    return cluster_pair_hash(
        pair.article.id,
        pair.candidate.id,
        pair.candidate.member_hash,
        prompt_version,
    )


def _pair_input(index: int, pair: GrayPair) -> PairJudgeInput:
    return PairJudgeInput(
        index=index,
        left=article_side(pair.article),
        right=event_side(pair.candidate),
    )


def _event_seed(cluster: NewCluster, now: datetime) -> EventSeed:
    seed = cluster.seed
    articles = [seed, *(member.article for member in cluster.members)]
    locations = member_locations(articles)
    location_name: str | None = None
    country_code: str | None = None
    if locations:
        first = locations[0]
        name = first.get("name")
        if isinstance(name, str) and name.strip():
            location_name = name.strip()
        code = first.get("country_code")
        if isinstance(code, str) and len(code) == 2:
            country_code = code.upper()
    category = seed.category.value
    color = PREDEFINED_CATEGORIES.get(category, {}).get(
        "color",
        DEFAULT_CATEGORY_COLOR,
    )
    return EventSeed(
        headline=headline(seed),
        summary=seed.fact,
        category=category,
        category_color=color,
        impact_level=impact_level(seed.severity),
        scope=seed.scope or EventScope.COUNTRY,
        event_time=seed.effective_time,
        first_reported_at=seed.published_at or now,
        latest_published_at=seed.published_at,
        now=now,
        location_name=location_name,
        country_code=country_code,
        locations=tuple(locations),
    )
