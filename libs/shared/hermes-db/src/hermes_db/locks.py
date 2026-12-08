from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine


logger = logging.getLogger(__name__)


@asynccontextmanager
async def advisory_lock(engine: AsyncEngine, key: int) -> AsyncGenerator[bool]:
    """Acquire a session-level PostgreSQL advisory lock for the given 64-bit key."""
    async with engine.connect() as conn:
        acquired = bool(await conn.scalar(select(func.pg_try_advisory_lock(key))))
        if not acquired:
            logger.warning("advisory lock %s is already held.", key)
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    await conn.execute(select(func.pg_advisory_unlock(key)))
                except SQLAlchemyError as exc:
                    # Session-level locks release automatically if the connection drops.
                    logger.warning(
                        "failed to explicitly unlock advisory lock %s: %s.",
                        key,
                        exc,
                    )
