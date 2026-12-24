import os
from pathlib import Path
from functools import lru_cache

from sqlalchemy import URL
from typing import Literal, Self
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import AliasChoices, Field, HttpUrl, SecretStr, model_validator


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        extra="ignore",
        str_strip_whitespace=True,
    )

    # worker metadata.
    APP: str = "hermes-worker"
    ENV: Literal["development", "staging", "production"] = "development"
    VERSION: str = "1.0.0"

    # db credentials.
    DB_HOST: str = "localhost"
    DB_PORT: int = Field(default=5432, gt=0, le=65535)
    DB_USER: str = "postgres"
    DB_PASSWORD: SecretStr
    DB_NAME: str = "hermes"
    DB_SSL_MODE: Literal["disable", "allow", "prefer", "require"] | None = None

    # primary and fallback llm credentials.
    LLM_MODEL: str = ""
    LLM_API: SecretStr = SecretStr("")
    LLM_MODEL_1: str | None = None
    LLM_API_1: SecretStr | None = None
    LLM_MODEL_KWARGS: dict[str, object] = Field(default_factory=dict)
    LLM_REQUEST_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0)

    # primary and fallback embedding credentials.
    EMBED_MODEL: str = ""
    EMBED_API: SecretStr = SecretStr("")
    EMBED_MODEL_1: str | None = None
    EMBED_API_1: SecretStr | None = None

    # optional per-task overrides; each falls back to the primary llm route.
    LABEL_MODEL: str | None = None
    LABEL_API: SecretStr | None = None
    LABEL_MODEL_KWARGS: dict[str, object] | None = None

    JUDGE_MODEL: str | None = None
    JUDGE_API: SecretStr | None = None
    JUDGE_MODEL_KWARGS: dict[str, object] | None = None

    DESCRIBE_MODEL: str | None = None
    DESCRIBE_API: SecretStr | None = None
    DESCRIBE_MODEL_KWARGS: dict[str, object] | None = None

    THREAD_MODEL: str | None = None
    THREAD_API: SecretStr | None = None
    THREAD_MODEL_KWARGS: dict[str, object] | None = None

    RELATIONSHIP_MODEL: str | None = None
    RELATIONSHIP_API: SecretStr | None = None
    RELATIONSHIP_MODEL_KWARGS: dict[str, object] | None = None

    # rate limits.
    RPM_LIMIT: int = Field(default=26, gt=0)
    EMBED_RPM_LIMIT: int = Field(default=90, gt=0)

    # langfuse tracing.
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: SecretStr = SecretStr("")
    LANGFUSE_HOST: HttpUrl = Field(
        default=HttpUrl("https://cloud.langfuse.com"),
        validation_alias=AliasChoices("LANGFUSE_HOST", "LANGFUSE_BASE_URL"),
    )

    # event lifecycle configuration.
    EVENT_STALE_HOURS: int = Field(default=96, gt=0)
    EVENT_ARCHIVE_HOURS: int = Field(default=240, gt=0)

    # event clustering.
    EVENT_CLUSTER_BATCH_SIZE: int = Field(default=100, gt=0)
    EVENT_CLUSTER_WINDOW_DAYS: int = Field(default=7, gt=0)
    EVENT_CLUSTER_ANN_LIMIT: int = Field(default=20, gt=0)
    EVENT_CLUSTER_COUNTRY_LIMIT: int = Field(default=20, gt=0)
    EVENT_CLUSTER_CANDIDATE_CAP: int = Field(default=40, gt=0)
    EVENT_CLUSTER_JUDGE_BATCH_SIZE: int = Field(default=10, gt=0, le=20)
    EVENT_CLUSTER_LLM_PAIRS_PER_RUN: int = Field(default=40, ge=0)

    # event description synthesis.
    EVENT_DESCRIBE_BATCH_SIZE: int = Field(default=5, gt=0, le=20)
    EVENT_DESCRIBE_MAX_FAMILIES: int = Field(default=8, gt=0, le=8)
    EVENT_DESCRIBE_MAX_LOCATIONS: int = Field(default=3, gt=0, le=3)
    EVENT_DESCRIBE_MAX_ACTORS: int = Field(default=6, gt=0, le=6)
    EVENT_DESCRIBE_MAX_ACTOR_GEOCODES: int = Field(default=3, ge=0)
    EVENT_DESCRIBE_MAX_HEADLINE_CHARS: int = Field(default=120, gt=0, le=120)
    EVENT_DESCRIBE_MAX_SUMMARY_CHARS: int = Field(default=900, gt=0, le=900)
    EVENT_DESCRIBE_MAX_ROUNDS: int = Field(default=20, gt=0)
    EVENT_DESCRIBE_CONCURRENCY: int = Field(default=5, gt=0)
    EVENT_DESCRIBE_WINDOW_MULTIPLIER: int = Field(default=4, gt=0)

    # importance scoring.
    EVENT_SCORE_PAGE_SIZE: int = Field(default=500, gt=0)

    # story threads.
    THREAD_EVENT_LIMIT: int = Field(default=200, gt=0)
    THREAD_CANDIDATE_LIMIT: int = Field(default=100, gt=0)
    THREAD_JUDGE_BATCH_SIZE: int = Field(default=10, gt=0, le=20)
    THREAD_LLM_PAIRS_PER_RUN: int = Field(default=25, ge=0)
    THREAD_MIN_GROUP: int = Field(default=2, ge=2)

    # duplicate event reconciliation.
    EVENT_RECONCILE_WINDOW_HOURS: int = Field(default=72, gt=0)
    EVENT_RECONCILE_LIMIT: int = Field(default=300, gt=0)
    EVENT_MERGE_LLM_PAIRS_PER_RUN: int = Field(default=25, ge=0)

    # group-level occurrence consolidation.
    EVENT_CONSOLIDATE_WINDOW_HOURS: int = Field(default=72, gt=0)
    EVENT_CONSOLIDATE_THREAD_LIMIT: int = Field(default=50, gt=0)
    EVENT_CONSOLIDATE_THREAD_EVENT_LIMIT: int = Field(default=20, gt=1)
    EVENT_CONSOLIDATE_LLM_THREADS_PER_RUN: int = Field(default=20, ge=0)

    # pairwise event relationships.
    RELATIONSHIP_EVENT_LIMIT: int = Field(default=100, gt=0)
    RELATIONSHIP_WINDOW_DAYS: int = Field(default=10, gt=0)
    RELATIONSHIP_NEIGHBORS_PER_EVENT: int = Field(default=8, gt=0)
    RELATIONSHIP_MIN_EMBEDDING_SIM: float = Field(default=0.62, ge=0.0, le=1.0)
    RELATIONSHIP_MIN_CONFIDENCE: float = Field(default=0.70, ge=0.0, le=1.0)
    RELATIONSHIP_BATCH_SIZE: int = Field(default=8, gt=0, le=20)
    RELATIONSHIP_LLM_PAIRS_PER_RUN: int = Field(default=30, ge=0)

    # article claim queue and per-run budgets.
    ARTICLE_CLAIM_BATCH_SIZE: int = Field(default=50, gt=0)
    ARTICLE_CLAIM_STALE_MINUTES: int = Field(default=30, gt=0)
    ARTICLE_MAX_ATTEMPTS: int = Field(default=3, ge=1)
    MAX_LLM_CALLS_PER_RUN: int = Field(default=160, gt=0)

    # ingestion window and fetch fan-out.
    ARTICLE_MAX_AGE_HOURS: int = Field(default=72, gt=0)
    ARTICLE_FUTURE_SKEW_HOURS: int = Field(default=2, ge=0)
    SOURCE_FETCH_CONCURRENCY: int = Field(default=5, gt=0)

    # article analysis: fetch, labeling, embeddings, families.
    ARTICLE_ANALYZE_BATCH_SIZE: int = Field(default=50, gt=0)
    ARTICLE_LABEL_BATCH_SIZE: int = Field(default=5, gt=0, le=20)
    ARTICLE_BODY_MIN_CHARS: int = Field(default=300, ge=0)
    ARTICLE_FETCH_CONNECT_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)
    ARTICLE_FETCH_READ_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0)
    ARTICLE_FETCH_MAX_BYTES: int = Field(default=2_000_000, gt=0)
    ARTICLE_FETCH_MAX_REDIRECTS: int = Field(default=5, ge=0)
    ARTICLE_FETCH_PER_HOST_CONCURRENCY: int = Field(default=2, gt=0)
    ARTICLE_FAMILY_WINDOW_DAYS: int = Field(default=7, gt=0)
    ARTICLE_FAMILY_MAX_CANDIDATES: int = Field(default=300, gt=0)
    # article analysis user-agent.
    @property
    def article_fetch_user_agent(self) -> str:
        return (
            f"Mozilla/5.0 (compatible; HermesNewsBot/{self.VERSION}; "
            "+https://github.com/paavann/hermes)"
        )

    # nominatim geocoding user agent.
    @property
    def nominatim_user_agent(self) -> str:
        return f"hermes/{self.VERSION} (https://github.com/paavann/hermes)"

    @model_validator(mode="after")
    def validate_semantics(self) -> Self:
        if self.EVENT_ARCHIVE_HOURS <= self.EVENT_STALE_HOURS:
            raise ValueError(
                "EVENT_ARCHIVE_HOURS must be greater than EVENT_STALE_HOURS"
            )
        if self.ENV == "production":
            missing = [
                name
                for name, val in (
                    ("LLM_API", self.LLM_API.get_secret_value()),
                    ("LLM_MODEL", self.LLM_MODEL),
                    ("EMBED_API", self.EMBED_API.get_secret_value()),
                    ("EMBED_MODEL", self.EMBED_MODEL),
                )
                if not val
            ]
            if missing:
                raise ValueError(
                    f"Missing required production settings: {', '.join(missing)}"
                )
        return self

    @property
    def db_url(self) -> URL:
        query: dict[str, str] = {}
        if self.DB_SSL_MODE is not None:
            query["ssl"] = self.DB_SSL_MODE
        elif self.ENV != "development":
            query["ssl"] = "require"
        return URL.create(
            drivername="postgresql+asyncpg",
            username=self.DB_USER,
            password=self.DB_PASSWORD.get_secret_value(),
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME,
            query=query,
        )


# anchor paths relative to this file rather than the current working directory.
# adjust `.parents[3]` depending on how deep this file sits inside your repo.
SERVICE_DIR = Path(__file__).resolve().parents[3]
REPO_ROOT = SERVICE_DIR.parents[1]

def _resolve_env_files(env: str) -> tuple[Path, ...]:
    return (
        REPO_ROOT / ".env",
        REPO_ROOT / f".env.{env}",
        REPO_ROOT / ".env.local",
        REPO_ROOT / f".env.{env}.local",
        SERVICE_DIR / ".env",
        SERVICE_DIR / f".env.{env}",
        SERVICE_DIR / ".env.local",
        SERVICE_DIR / f".env.{env}.local",
    )


@lru_cache
def get_settings() -> Settings:
    # bootstrap ENV strictly from the process environment so it stays consistent
    # with the .env.<env> files being loaded.
    raw_env = os.getenv("ENV", "development").strip().lower()
    env_files = _resolve_env_files(raw_env)

    # ensure ENV inside Settings matches the process environment rather than
    # being silently overridden by a base .env file.
    return Settings(ENV=raw_env, _env_file=env_files)  # type: ignore[arg-type]


def __getattr__(name: str) -> Settings:
    if name == "settings":
        return get_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
