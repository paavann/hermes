from datetime import UTC, datetime
from hermes_db.queries.events import read
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services import event_scoring


class ScoreStage:
    name = StageName.SCORE

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()
        now = datetime.now(UTC)
        page_size = ctx.settings.EVENT_SCORE_PAGE_SIZE
        after_id = None

        while True:
            async with ctx.session_factory() as session:
                states = await read.active_event_states(
                    session,
                    after_id=after_id,
                    limit=page_size,
                )
                if not states:
                    break
                results = await event_scoring.rescore_events(session, states, now=now)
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
