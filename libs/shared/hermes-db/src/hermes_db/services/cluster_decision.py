from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import ClusterDecisionKind
from hermes_db.models.events.cluster_decision import ClusterDecision


class ClusterDecisionEntry(TypedDict):
    pair_hash: str
    decision: ClusterDecisionKind
    confidence: float | None
    model: str | None
    prompt_version: str | None


class ClusterDecisionService:
    """Reads and writes cached pairwise adjudications.

    Decisions are content-addressed by ``pair_hash``; callers include the
    article id, event id, and event member hash so a changed cluster misses.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, pair_hash: str) -> ClusterDecision | None:
        stmt = select(ClusterDecision).where(
            ClusterDecision.pair_hash == pair_hash
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_many(
        self,
        pair_hashes: Sequence[str],
    ) -> dict[str, ClusterDecision]:
        hashes = list(dict.fromkeys(pair_hashes))
        if not hashes:
            return {}
        stmt = select(ClusterDecision).where(ClusterDecision.pair_hash.in_(hashes))
        rows = (await self._session.execute(stmt)).scalars().all()
        return {row.pair_hash: row for row in rows}

    async def save(
        self,
        *,
        pair_hash: str,
        decision: ClusterDecisionKind,
        confidence: float | None,
        model: str | None,
        prompt_version: str | None,
    ) -> ClusterDecision:
        values = {
            "pair_hash": pair_hash,
            "decision": decision,
            "confidence": confidence,
            "model": model,
            "prompt_version": prompt_version,
            "created_at": datetime.now(UTC),
        }
        stmt = (
            pg_insert(ClusterDecision)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["pair_hash"],
                set_={
                    "decision": decision,
                    "confidence": confidence,
                    "model": model,
                    "prompt_version": prompt_version,
                },
            )
            .returning(ClusterDecision)
        )
        return (await self._session.execute(stmt)).scalar_one()

    async def save_many(self, entries: Sequence[ClusterDecisionEntry]) -> None:
        if not entries:
            return
        now = datetime.now(UTC)
        deduped: dict[str, dict[str, object]] = {}
        for entry in entries:
            deduped[entry["pair_hash"]] = {
                "pair_hash": entry["pair_hash"],
                "decision": entry["decision"],
                "confidence": entry["confidence"],
                "model": entry["model"],
                "prompt_version": entry["prompt_version"],
                "created_at": now,
            }
        stmt = pg_insert(ClusterDecision).values(list(deduped.values()))
        stmt = stmt.on_conflict_do_update(
            index_elements=["pair_hash"],
            set_={
                "decision": stmt.excluded.decision,
                "confidence": stmt.excluded.confidence,
                "model": stmt.excluded.model,
                "prompt_version": stmt.excluded.prompt_version,
            },
        )
        await self._session.execute(stmt)
