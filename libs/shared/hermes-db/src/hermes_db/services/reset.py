import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


logger = logging.getLogger(__name__)

RESET_STATEMENTS = (
    "DROP EXTENSION IF EXISTS vector CASCADE",
    "DROP EXTENSION IF EXISTS postgis CASCADE",
    "DROP SCHEMA IF EXISTS public CASCADE",
    "CREATE SCHEMA public",
    "CREATE EXTENSION IF NOT EXISTS postgis",
    "CREATE EXTENSION IF NOT EXISTS vector",
)


async def reset_local_schema(session: AsyncSession) -> None:
    """Drop local database objects and re-create required extensions."""
    logger.warning("dropping local database objects and re-creating extensions.")
    for statement in RESET_STATEMENTS:
        await session.execute(text(statement))
    await session.commit()
