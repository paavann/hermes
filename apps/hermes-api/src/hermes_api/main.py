import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from hermes_db import close_db, init_db
from langgraph.checkpoint.memory import InMemorySaver
from utils_py import setup_logging
from hermes_api.api.v1.router import api_router
from hermes_api.core.config import settings
from hermes_api.core.errors import register_err_handlers
from hermes_api.services.ai_service import AiService
from hermes_api.services.chat_service import ChatRuntime


if TYPE_CHECKING:
    from langgraph.checkpoint.base import BaseCheckpointSaver


setup_logging()
logger = logging.getLogger(__name__)


def create_ai_services(
    checkpointer: BaseCheckpointSaver[str] | None = None,
) -> tuple[AiService | None, ChatRuntime | None]:
    ai_service: AiService | None = None
    chat_runtime: ChatRuntime | None = None
    try:
        ai_service = AiService(settings)
        chat_runtime = (
            ChatRuntime.from_settings(
                settings,
                ai_service=ai_service,
                checkpointer=checkpointer,
            )
            if ai_service is not None
            else None
        )
        if chat_runtime is None:
            logger.warning(
                "conversational chat is unavailable and will return 503 error."
            )
    except Exception as exc:
        logger.warning(
            "failed to configure ai service. ai features will be unavailable. error: %s.",
            exc,
        )
    return ai_service, chat_runtime


async def _open_checkpointer(
    stack: AsyncExitStack,
) -> BaseCheckpointSaver[str]:
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg import AsyncConnection
        from psycopg.rows import DictRow, dict_row
        from psycopg_pool import AsyncConnectionPool

        # pooled checkpointer with health checks so neon's idle ssl timeout
        # does not leave a dead singleton connection for the lifetime of the server.
        pool: AsyncConnectionPool[
            AsyncConnection[DictRow]
        ] = await stack.enter_async_context(
            AsyncConnectionPool(
                conninfo=settings.checkpoint_db_url,
                connection_class=AsyncConnection[DictRow],
                min_size=0,
                max_size=5,
                max_idle=120,
                kwargs={
                    "autocommit": True,
                    "prepare_threshold": 0,
                    "row_factory": dict_row,
                },
                check=AsyncConnectionPool[AsyncConnection[DictRow]].check_connection,
            )
        )
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        logger.info("langgraph checkpointer initialized.")
        return saver
    except Exception as exc:
        logger.warning(
            "langgraph checkpointer unavailable; chat memory will not persist across restarts: %s.",
            exc,
        )
        return InMemorySaver()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    logger.info(
        "initializing database connection to %s:%s/%s...",
        settings.DB_HOST,
        settings.DB_PORT,
        settings.DB_NAME,
    )
    await init_db(db_url=settings.db_url)

    async with AsyncExitStack() as stack:
        checkpointer = await _open_checkpointer(stack)
        ai_service, chat_runtime = create_ai_services(checkpointer)
        app.state.ai_service = ai_service
        app.state.chat_runtime = chat_runtime

        logger.info("hermes api running on port %s.", settings.API_PORT)
        try:
            yield
        finally:
            logger.info("shutting down server...")
            if chat_runtime is not None:
                await chat_runtime.aclose()
            if ai_service is not None:
                await ai_service.aclose()
            await close_db()


app = FastAPI(title="hermes api", version=settings.VERSION, lifespan=lifespan)
register_err_handlers(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

app.include_router(api_router, prefix=settings.API_BASE_PATH)


@app.get("/")
def index() -> dict[str, str]:
    return {"message": "hermes is running..."}
