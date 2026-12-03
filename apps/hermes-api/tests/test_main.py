import asyncio
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import FastAPI
from hermes_api.core.config import settings
from hermes_api.main import _open_checkpointer, lifespan


def test_lifespan_initializes_and_closes_db():
    async def _test():
        app = FastAPI()
        with (
            patch("hermes_api.main.init_db", new_callable=AsyncMock) as mock_init_db,
            patch("hermes_api.main.close_db", new_callable=AsyncMock) as mock_close_db,
        ):
            async with lifespan(app):
                mock_init_db.assert_awaited_once_with(db_url=settings.db_url)
                mock_close_db.assert_not_awaited()

            mock_close_db.assert_awaited_once()

    asyncio.run(_test())


def test_open_checkpointer_allows_pool_to_scale_to_zero():
    async def _test():
        pool_cm = MagicMock()
        pool_cm.__aenter__ = AsyncMock(return_value=pool_cm)
        pool_cm.__aexit__ = AsyncMock(return_value=False)

        saver = MagicMock()
        saver.setup = AsyncMock()

        with (
            patch(
                "psycopg_pool.AsyncConnectionPool",
                return_value=pool_cm,
            ) as mock_pool_cls,
            patch(
                "langgraph.checkpoint.postgres.aio.AsyncPostgresSaver",
                return_value=saver,
            ),
        ):
            async with AsyncExitStack() as stack:
                result = await _open_checkpointer(stack)

            assert result is saver
            kwargs = mock_pool_cls.call_args.kwargs
            assert kwargs["min_size"] == 0
            assert kwargs["max_idle"] == 120
            saver.setup.assert_awaited_once()

    asyncio.run(_test())
