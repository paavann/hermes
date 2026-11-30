import os
from functools import lru_cache
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # server metadata.
    APP: str = "hermes"
    ENV: str = "development"
    API_PORT: int = 8000
    VERSION: str = "1.0.0"
    API_BASE_PATH: str = "/api/v1"

    # db credentials.
    DB_HOST: str = "localhost"
    DB_PORT: int = 5432
    DB_USER: str
    DB_PASSWORD: str
    DB_NAME: str
    CHECKPOINT_DB_URL: str = ""

    # primary and fallback llm (secondary) credentials.
    LLM_API: str = ""
    LLM_MODEL: str = ""
    LLM_API_1: str | None = None
    LLM_MODEL_1: str | None = None

    # primary and fallback embed model (secondary) credentials.
    EMBED_API: str = ""
    EMBED_MODEL: str = ""
    EMBED_API_1: str | None = None
    EMBED_MODEL_1: str | None = None

    # rate limit configuration.
    RPM_LIMIT: int = 26
    EMBED_RPM_LIMIT: int = 90

    # nominatim geocoding service.
    NOMINATIM_USER_AGENT: str = (
        "HermesGeospatialNews/1.0 (https://github.com/paavann/hermes)"
    )

    # chat configuration.
    CHAT_ENABLED: bool = True
    CHAT_MODEL: str = ""
    CHAT_API: str = ""
    CHAT_MODEL_1: str | None = None
    CHAT_API_1: str | None = None
    PLAN_MODEL: str = ""
    PLAN_API: str = ""
    PLAN_MODEL_1: str | None = None
    PLAN_API_1: str | None = None
    TAVILY_API_KEY: str = ""

    # chat router and request guards.
    CHAT_RPM_LIMIT: int = 60
    CHAT_RATE_LIMIT_REQUESTS: int = 10
    CHAT_RATE_LIMIT_WINDOW_SECONDS: int = 60
    CHAT_DAILY_TOKEN_BUDGET: int = 500_000
    CHAT_MAX_CONCURRENT: int = 4
    CHAT_QUEUE_TIMEOUT_SECONDS: float = 5.0
    TRUST_PROXY_HEADERS: bool = False

    # chat retrieval and answer limits.
    CHAT_RETRIEVAL_TOP_K: int = 8
    CHAT_MIN_LOCAL_RESULTS: int = 2
    CHAT_MIN_SEMANTIC_SIMILARITY: float = 0.20
    CHAT_FRESHNESS_HOURS: int = 24
    CHAT_MAX_MESSAGE_CHARS: int = 4000
    CHAT_MAX_OUTPUT_TOKENS: int = 1200
    CHAT_MODEL_KWARGS: dict[str, object] = Field(default_factory=dict)
    PLAN_MODEL_KWARGS: dict[str, object] = Field(default_factory=dict)
    CHAT_WEB_TIMEOUT_SECONDS: float = 8.0
    CHAT_FIRST_TOKEN_TIMEOUT_SECONDS: float = 30.0
    CHAT_TOTAL_TIMEOUT_SECONDS: float = 120.0
    CHAT_REQUEST_TIMEOUT_SECONDS: float | None = 20.0
    CHAT_STREAM_INCLUDE_USAGE: bool = True

    # cors configuration.
    CORS_ORIGINS: list[str] = ["*"]

    # langfuse tracing.
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: str = ""
    LANGFUSE_HOST: str = Field(
        default="https://cloud.langfuse.com",
        validation_alias=AliasChoices("LANGFUSE_HOST", "LANGFUSE_BASE_URL"),
    )
    LANGFUSE_BASE_URL: str | None = None
    LANGFUSE_MASK_CONTENT: bool = True

    # database connection url.
    @property
    def db_url(self) -> URL:
        query = {}
        host = self.DB_HOST
        if host not in ("localhost", "127.0.0.1", "hermes-db"):
            query["ssl"] = "require"
        return URL.create(
            drivername="postgresql+asyncpg",
            username=self.DB_USER,
            password=self.DB_PASSWORD,
            host=host,
            port=self.DB_PORT,
            database=self.DB_NAME,
            query=query,
        )

    @property
    def checkpoint_db_url(self) -> str:
        """psycopg connection string for the LangGraph checkpointer."""
        if self.CHECKPOINT_DB_URL.strip():
            return self.CHECKPOINT_DB_URL
        query = dict(self.db_url.query)
        if "ssl" in query:
            query["sslmode"] = query.pop("ssl")
        return self.db_url.set(drivername="postgresql", query=query).render_as_string(
            hide_password=False
        )


@lru_cache
def get_settings() -> Settings:
    env = os.getenv("ENV", "development").lower()
    # Base directory for env files: fall back to project root, then try hermes-api app dir
    # This allows per-app .env.development files (with LLM/CHAT vars) alongside project-level .env
    project_env_files = (
        "../../.env",
        f"../../.env.{env}",
        "../../.env.local",
        f"../../.env.{env}.local",
        ".env",
        f".env.{env}",
        ".env.local",
        f".env.{env}.local",
    )
    # Additional: try the hermes-api app directory for app-specific .env files
    # (e.g. LLM_API, CHAT_MODEL, PLAN_MODEL are typically kept here)
    api_app_env_files = (
        "apps/hermes-api/.env",
        f"apps/hermes-api/.env.{env}",
        "apps/hermes-api/.env.local",
        f"apps/hermes-api/.env.{env}.local",
    )
    # Prepend app-specific files so they take precedence over project-level vars
    all_env_files = api_app_env_files + project_env_files
    return Settings(_env_file=all_env_files)  # pyright: ignore[reportCallIssue]


settings = get_settings()
