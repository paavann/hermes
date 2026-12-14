from __future__ import annotations
from datetime import UTC, datetime
from hermes_db.queries.events import scoring
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.stages.types import StageName, StageStats


class ScoreStage:
    """Recompute the single importance score for every active event."""

    name = StageName.SCORE

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()
        now = datetime.now(UTC)
        page_size = ctx.settings.EVENT_SCORE_PAGE_SIZE
        after_id = None

        while True:
            async with ctx.session_factory() as session:
                states = await scoring.active_states(
                    session,
                    after_id=after_id,
                    limit=page_size,
                )
                if not states:
                    break
                results = await scoring.rescore_page(session, states, now=now)
                for result in results:
                    stats.add("scored")
                    if result.capped:
                        stats.add("capped_single_source")
                    if result.breaking_override:
                        stats.add("breaking")
                await session.commit()

            if len(states) < page_size:
                break
            after_id = states[-1].id

        return stats
