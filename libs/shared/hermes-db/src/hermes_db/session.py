import logging
from collections.abc import AsyncGenerator

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from hermes_db.pgvector_codecs import register_pgvector_on_engine


logger = logging.getLogger(__name__)

engine: AsyncEngine | None = None
AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise


async def init_db(
    db_url: URL | None = None,
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
) -> None:
    global engine

    if db_url is not None:
        if engine is not None:
            await engine.dispose()
        engine = create_async_engine(
            db_url,
            echo=False,
            pool_size=pool_size,
            pool_pre_ping=True,
            max_overflow=max_overflow,
            connect_args={"statement_cache_size": 0},
        )
        register_pgvector_on_engine(engine)
        AsyncSessionLocal.configure(bind=engine)
    elif engine is None:
        raise ValueError(
            "db url must be provided when database engine is not initialized."
        )

    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        logger.info("successfully connected to the database.")
    except Exception:
        logger.error("failed to connect to the database.")
        raise


async def close_db() -> None:
    global engine
    if engine is not None:
        await engine.dispose()
        engine = None
    logger.info("database connection closed.")


def get_engine() -> AsyncEngine:
    if engine is None:
        raise RuntimeError(
            "database engine is not initialized; call init_db() before get_engine()."
        )
    return engine
