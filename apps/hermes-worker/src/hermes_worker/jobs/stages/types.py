from __future__ import annotations
import enum
from dataclasses import dataclass, field
from typing import Protocol
from hermes_worker.jobs.context import JobContext


class StageName(enum.StrEnum):
    INGEST = "ingest"
    ANALYZE = "analyze"
    CLUSTER = "cluster"
    DESCRIBE = "describe"
    SCORE = "score"
    THREAD = "thread"
    RECONCILE = "reconcile"
    CONSOLIDATE = "consolidate"
    RELATIONSHIP = "relationship"
    REQUEUE_CLAIMS = "requeue-claims"
    REQUEUE_ARTICLES = "requeue-articles"
    EVENT_LIFECYCLE = "event-lifecycle"
    THREAD_LIFECYCLE = "thread-lifecycle"
    MAINTENANCE = "maintenance"
    HEALTHCHECK = "healthcheck"


class StageOutcome(enum.StrEnum):
    SUCCEEDED = "succeeded"
    SKIPPED = "skipped"


@dataclass(slots=True)
class StageStats:
    counters: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount


class Stage(Protocol):
    @property
    def name(self) -> StageName: ...
    async def run(self, ctx: JobContext) -> StageStats: ...
