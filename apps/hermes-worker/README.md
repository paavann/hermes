# Hermes Ingestion & Lifecycle Worker (`hermes-worker`)

[![Python 3.14+](https://img.shields.io/badge/Python-3.14+-3776AB?style=flat&logo=python&logoColor=white)](https://www.python.org/)
[![AWS Fargate](https://img.shields.io/badge/AWS-ECS_Fargate-FF9900?style=flat&logo=amazonaws&logoColor=white)](https://aws.amazon.com/fargate/)
[![Amazon EventBridge](https://img.shields.io/badge/AWS-EventBridge-FF4F8B?style=flat&logo=amazonwebservices&logoColor=white)](https://aws.amazon.com/eventbridge/)
[![PostGIS](https://img.shields.io/badge/PostGIS-3.4-336791?style=flat&logo=postgresql&logoColor=white)](https://postgis.net)
[![pgvector](https://img.shields.io/badge/pgvector-halfvec(2048)-blue?style=flat)](https://github.com/pgvector/pgvector)
[![Langfuse](https://img.shields.io/badge/Observability-Langfuse-EE5E2A?style=flat&logo=langfuse&logoColor=white)](https://langfuse.com)

`hermes-worker` is the autonomous, headless ingestion and data lifecycle worker for Project Hermes. Built as a batch CLI in **Python 3.14+**, it fetches global news feeds, builds incident-level events, resolves coordinates through a grounded geocoding shield, and maintains event and thread lifecycle state.

The worker operates completely decoupled from [`apps/hermes-api`](../hermes-api), ensuring that compute-heavy XML parsing, embeddings, and LLM inference never contend with client map queries.

---

## Operational Model

In production (`ap-southeast-2` / Sydney), `hermes-worker` runs as an **ephemeral, serverless `linux/arm64` batch container** on **AWS ECS Fargate** (cluster `hermes-cluster`, Task Definition `hermes-worker`, `0.25 vCPU` / `0.5 GB RAM`) built from [`Dockerfile`](Dockerfile) and pushed to private **Amazon ECR** repository `v1/hermes-worker` via [`.github/workflows/cd-worker.yml`](../../.github/workflows/cd-worker.yml). Sensitive secrets (`DB_PASSWORD`, `LLM_API`, `EMBED_API`, Langfuse keys) live in **AWS Secrets Manager (`prod/hermes/worker`)** and are injected via `hermesWorkerExecutionRole` inside egress-only security group `hermesworker-sg` (Auto-assign public IP: `ENABLED`). Three **Amazon EventBridge Scheduler** rules invoke ECS `RunTask` with JSON `containerOverrides` (`ingest-articles` hourly, `build-events` hourly, `maintain-events` daily), while Task Definition Revision 2 (`hermes-worker:2`) adds `LLM_MODEL_KWARGS` (`enable_thinking: false`) and `LLM_REQUEST_TIMEOUT_SECONDS=45` for NVIDIA NIM stability.

```mermaid
flowchart LR
    EventBridge["Amazon EventBridge Scheduler\n(ingest-articles 1h / build-events 1h / maintain-events 1d)"] -->|"ecs:RunTask + containerOverrides"| Fargate["AWS ECS Fargate (hermes-cluster / hermes-worker)\n0.25 vCPU • 0.5 GB RAM • linux/arm64"]
    Fargate --> PreStart["alembic upgrade head -> command"]
    PreStart --> NeonDB[("Neon PostgreSQL\n(PostGIS + pgvector)")]
    PreStart -->|"exit 0 / 1 + CloudWatch /ecs/hermes-worker"| Teardown["Telemetry flush & pool disposal"]
```

### Key Architectural Invariants

- **12-Factor Run-and-Die Execution**: Contains zero internal loops, cron daemons, or long-lived background schedulers (e.g. Celery or APScheduler). The container entrypoint runs `alembic upgrade head`, executes one command, flushes telemetry, disposes database pools, and terminates cleanly (`sys.exit(0)` on success, `sys.exit(1)` on error).
- **Connection Lifespan & Resilient Locking**: Every database-backed CLI handler executes inside [`db_lifespan()`](src/hermes_worker/core/lifespan.py) (`init_db(db_url=settings.db_url, pool_size=2, max_overflow=3)` -> `close_db()`). [`advisory_lock()`](../../libs/shared/hermes-db/src/hermes_db/locks.py) (paired with lock keys in [`locks.py`](src/hermes_worker/jobs/locks.py)) catches `SQLAlchemyError` on `pg_advisory_unlock` so closed idle Neon connections do not force non-zero exits (session-level Postgres locks release on disconnect). `audit-sources` is network-only and skips database initialization.
- **Claim-Based Work Queue**: Articles transition through `NEW -> ANALYZING -> LABELED -> CLUSTERED`, with `REJECTED` (`LABEL` / `GATE`) and `FAILED` (exhausted retries) as terminal states. Claims use `UPDATE ... FOR UPDATE SKIP LOCKED` and are owned by the stage transaction.
- **Bounded Work**: Every stage works in bounded batches. Never accumulate all feeds, articles, or events in memory.
- **Grounded Geocoding Shield**: Enforces OpenStreetMap Nominatim's 1 req/s usage policy via a token-bucket rate limiter. Results are cached in `geocode_cache`, with non-locatable terms permanently stored as negative cache entries (`latitude=NULL`, `longitude=NULL`).

> [!NOTE]
> For stage flowcharts, command cadence, and schema details, see [apps/hermes-worker/docs/architecture.md](docs/architecture.md).

---

## CLI Commands & Targets

All tasks can be executed via Nx targets or directly through `uv`:

| Action | Nx Target | Direct CLI Command | Description |
| :--- | :--- | :--- | :--- |
| **Ingest Articles** | `npx nx run hermes-worker:ingest-articles` | `uv run hermes-worker ingest-articles` | Syncs the source registry, fetches due feeds, writes the deduplicated ledger, and runs `ANALYZE` (transient fetch, labeling, embeddings, syndication families). Add `--force` to bypass fetch intervals. |
| **Build Events** | `npx nx run hermes-worker:build-events` | `uv run hermes-worker build-events` | Executes `CLUSTER -> DESCRIBE -> SCORE -> RECONCILE -> THREAD -> CONSOLIDATE -> RELATIONSHIP` to cluster articles into incident pins, synthesize headlines/actors, compute `importance_score`, merge duplicates, group story threads, collapse same-occurrence coverage, and link causal/correlative relationships. |
| **Audit Sources** | `npx nx run hermes-worker:audit-sources` | `uv run hermes-worker audit-sources` | Probes configured feeds and sample articles read-only (no database session). |
| **Maintain Events** | `npx nx run hermes-worker:maintain-events` | `uv run hermes-worker maintain-events` | Runs `REQUEUE_CLAIMS`, `EVENT_LIFECYCLE`, `THREAD_LIFECYCLE`, and `MAINTENANCE` (reconcile counts, retention sweeps, consistency checks). Add `--requeue --since <YYYY-MM-DD>` to reset `FAILED`/`REJECTED` articles. |
| **Healthcheck** | `npx nx run hermes-worker:healthcheck` | `uv run hermes-worker healthcheck` | Verifies database connectivity, claim-queue schema, queue depth, and stale claims. Read-only. |
| **Reset DB** | `npx nx run hermes-worker:reset-db` | `uv run hermes-worker reset-db --yes` | Drops local database objects only, guarded by a host/environment check. Never use against production. |

---

## Pipeline Capabilities

1. **Job Runtime**: `jobs/context.py`, `jobs/stages/runner.py`, and `jobs/locks.py` (with `hermes_db.advisory_lock`) provide the stage contract, per-run `MAX_LLM_CALLS_PER_RUN` budget, ordered stage execution, and PostgreSQL advisory locks (`ingest-articles`, `build-events`, `maintain-events`).
2. **Article Claim Queue**: `hermes_db.queries.articles.queue` claims, marks, fails, and requeues articles with `UPDATE ... FOR UPDATE SKIP LOCKED`.
3. **Ingestion & Transient Fetch**: `ingest-articles` syncs the 20-source catalog (`sources.json`), falls back to alternate/Google News feeds on failure, transiently fetches `FULL_TEXT` articles safely (SSRF validation, per-host concurrency, `robots.txt`), and falls back to `feed_summary` on paywalls or errors.
4. **Labeling, Embeddings & Syndication Families**: `ANALYZE` extracts factual labels (`is_event`, `certainty`, impact/specificity, entities, locations), enforces deterministic reject gates (non-events and `missing_fact` at `LABEL`; editorial formats or low specificity at `GATE`), embeds accepted articles (deferred `halfvec(2048)`), and groups wire reprints into `article_families`.
5. **Clustering, Synthesis & Scoring**: `build-events` matches articles into incident `Event` clusters (hybrid vector + metadata scoring + gray-band LLM pair judging), synthesizes headlines/summaries/actors (`DESCRIBE`), geocodes locations and actor anchors via Nominatim, and recomputes deterministic `importance_score` (`score-v2`) and `SelectionTier` (`SCORE`).
6. **Reconciliation, Threads, Consolidation & Relationships**: `RECONCILE` merges duplicate events non-destructively (`merged_into_id`), `THREAD` maintains persistent developing/topic story groups, `CONSOLIDATE` merges events that a thread assigns to one occurrence (previews, hearings, reactions), and `RELATIONSHIP` discovers cross-event links (`CAUSED`, `FOLLOW_UP`, `REACTION`, `RELATED`) and auto-merges high-confidence `SAME_INCIDENT` duplicates.
7. **Lifecycle & Retention**: `maintain-events` requeues stale `ANALYZING` claims, runs `ACTIVE -> STALE (96h) -> ARCHIVED (240h)` and `ACTIVE -> DORMANT (7d) -> ENDED (30d)` transitions, reconciles aggregate counters, and enforces retention limits.

---

## Configuration & Environment Variables

Settings are managed via `pydantic-settings` in [`core/config.py`](src/hermes_worker/core/config.py), loading `.env`, `.env.<ENV>`, `.env.local`, and `.env.<ENV>.local` from repo root and `apps/hermes-worker/`:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `APP` / `ENV` / `VERSION` | `"hermes-worker"` / `development` / `"1.0.0"` | Worker metadata and environment (`development`, `staging`, `production`). |
| `DB_HOST` | `localhost` | PostgreSQL host endpoint. |
| `DB_PORT` | `5432` | PostgreSQL port. |
| `DB_USER` | `postgres` | Database username. |
| `DB_PASSWORD` | *Required* | Database user password. |
| `DB_NAME` | `hermes` | Database name. |
| `DB_SSL_MODE` | `None` | Optional SSL mode override (`disable`, `allow`, `prefer`, `require`). Non-development defaults to `require`. |
| `LLM_API` / `LLM_MODEL` | `""` | Primary LLM API key and model identifier (required in production). |
| `LLM_API_1` / `LLM_MODEL_1` | `None` | Optional fallback LLM route. |
| `LLM_MODEL_KWARGS` | `{}` | Default provider kwargs forwarded on LLM calls. |
| `LLM_REQUEST_TIMEOUT_SECONDS` | `120.0` | Timeout per worker LLM completion request. |
| `EMBED_API` / `EMBED_MODEL` | `""` | Primary embedding API key and model identifier (required in production). |
| `EMBED_API_1` / `EMBED_MODEL_1` | `None` | Optional fallback embedding route. |
| `RPM_LIMIT` / `EMBED_RPM_LIMIT` | `26` / `90` | Token-bucket rate limits (req/min) for LLM and embedding calls. |
| `EVENT_STALE_HOURS` / `EVENT_ARCHIVE_HOURS` | `96` / `240` | Inactivity cutoffs for `ACTIVE -> STALE -> ARCHIVED` event transitions. |
| `ARTICLE_CLAIM_BATCH_SIZE` / `ARTICLE_CLAIM_STALE_MINUTES` / `ARTICLE_MAX_ATTEMPTS` | `50` / `30` / `3` | Claim batch size, abandonment age, and retry cap before `FAILED`. |
| `ARTICLE_MAX_AGE_HOURS` / `ARTICLE_FUTURE_SKEW_HOURS` | `72` / `2` | Ingest entry freshness window and future timestamp clamp. |
| `SOURCE_FETCH_CONCURRENCY` | `5` | Maximum concurrent source fetches per ingest run. |
| `ARTICLE_ANALYZE_BATCH_SIZE` / `ARTICLE_LABEL_BATCH_SIZE` | `50` / `5` | Article claim batch and LLM label sub-batch sizes. |
| `ARTICLE_BODY_MIN_CHARS` | `300` | Minimum extracted full-text body length before falling back to `feed_summary`. |
| `ARTICLE_FETCH_CONNECT_TIMEOUT_SECONDS` / `ARTICLE_FETCH_READ_TIMEOUT_SECONDS` / `ARTICLE_FETCH_MAX_BYTES` / `ARTICLE_FETCH_MAX_REDIRECTS` / `ARTICLE_FETCH_PER_HOST_CONCURRENCY` | `5.0` / `10.0` / `2000000` / `5` / `2` | SSRF-safe transient body fetch timeouts, payload cap, redirect limit, and per-host concurrency. |
| `ARTICLE_FAMILY_WINDOW_DAYS` / `ARTICLE_FAMILY_MAX_CANDIDATES` | `7` / `300` | Syndication family candidate search window and cap. |
| `EVENT_CLUSTER_BATCH_SIZE` / `EVENT_CLUSTER_WAVE_SIZE` / `EVENT_CLUSTER_WINDOW_DAYS` | `100` / `10` / `7` | Event clustering batch size, incremental wave size, and candidate lookback window. |
| `EVENT_CLUSTER_ANN_LIMIT` / `EVENT_CLUSTER_COUNTRY_LIMIT` / `EVENT_CLUSTER_CANDIDATE_CAP` | `20` / `20` / `40` | ANN neighbor limit, same-country block limit, and total candidate cap per article. |
| `EVENT_CLUSTER_JUDGE_BATCH_SIZE` / `EVENT_CLUSTER_LLM_PAIRS_PER_RUN` | `10` / `40` | Clustering gray-band LLM batch size and per-run pair cap. |
| `EVENT_DESCRIBE_BATCH_SIZE` / `EVENT_DESCRIBE_MAX_FAMILIES` / `EVENT_DESCRIBE_MAX_ROUNDS` / `EVENT_DESCRIBE_CONCURRENCY` / `EVENT_DESCRIBE_WINDOW_MULTIPLIER` | `5` / `8` / `20` / `5` / `4` | Event synthesis batch limit, family cap, round cap, concurrency, and candidate window multiplier (plus `EVENT_DESCRIBE_MAX_LOCATIONS=3`, `EVENT_DESCRIBE_MAX_ACTORS=6`, `EVENT_DESCRIBE_MAX_ACTOR_GEOCODES=3`, `EVENT_DESCRIBE_MAX_HEADLINE_CHARS=120`, `EVENT_DESCRIBE_MAX_SUMMARY_CHARS=900`). |
| `EVENT_SCORE_PAGE_SIZE` | `500` | Pagination batch size for deterministic scoring sweeps. |
| `EVENT_RECONCILE_WINDOW_HOURS` / `EVENT_RECONCILE_LIMIT` / `EVENT_MERGE_LLM_PAIRS_PER_RUN` | `72` / `300` / `25` | Duplicate event reconciliation lookback, cap, and LLM pair budget. |
| `EVENT_CONSOLIDATE_WINDOW_HOURS` / `EVENT_CONSOLIDATE_THREAD_LIMIT` / `EVENT_CONSOLIDATE_THREAD_EVENT_LIMIT` / `EVENT_CONSOLIDATE_LLM_THREADS_PER_RUN` | `72` / `50` / `20` / `20` | Story-thread lookback, thread cap, events per consolidation prompt, and per-run LLM thread budget. |
| `RELATIONSHIP_EVENT_LIMIT` / `RELATIONSHIP_WINDOW_DAYS` / `RELATIONSHIP_NEIGHBORS_PER_EVENT` / `RELATIONSHIP_LLM_PAIRS_PER_RUN` | `100` / `10` / `8` / `30` | Relationship discovery anchor cap, lookback window, ANN neighbor cap, and LLM pair budget (plus `RELATIONSHIP_MIN_EMBEDDING_SIM=0.62`, `RELATIONSHIP_MIN_CONFIDENCE=0.70`, `RELATIONSHIP_BATCH_SIZE=8`). |
| `THREAD_EVENT_LIMIT` / `THREAD_CANDIDATE_LIMIT` / `THREAD_JUDGE_BATCH_SIZE` / `THREAD_LLM_PAIRS_PER_RUN` / `THREAD_MIN_GROUP` | `200` / `100` / `10` / `25` / `2` | Unthreaded event batch, thread candidate cap, LLM batch size, judge budget, and minimum shared-entity group size. |
| `MAX_LLM_CALLS_PER_RUN` | `160` | Hard per-run structured LLM call budget across stages. |
| `LABEL_*` / `JUDGE_*` / `DESCRIBE_*` / `THREAD_*` / `RELATIONSHIP_*` (`_MODEL`, `_API`, `_MODEL_KWARGS`) | `None` | Optional per-task route overrides; each falls back to `LLM_MODEL` / `LLM_API`. |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | `""` | Langfuse project credentials. When both are set, activates opt-in tracing. |
| `LANGFUSE_HOST` | `https://cloud.langfuse.com` | Langfuse ingestion base URL (also accepts alias `LANGFUSE_BASE_URL`). |

---

## Observability & Tracing (Langfuse)

`hermes-worker` integrates with [Langfuse](https://langfuse.com) via `libs/shared/hermes-ai`:

- **Opt-in Activation**: Enabled automatically when both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are provided. If omitted, jobs run normally without tracing overhead.
- **Structured Completion**: LLM stages use `complete_json(...)` with schema repair and process-local `LlmUsage` accounting (calls, input/output tokens, repairs).
- **Service & Environment Tags**: Traces are tagged with `["hermes-worker", ENV]` to isolate worker telemetry from API traffic and distinguish local runs from production.
- **Critical Flush-on-Exit**: Both `run_stages()` (`_run_sequence` finally block) and `JobContext.aclose()` call `JobContext.flush_telemetry()` -> `HermesAi.aclose()` -> `LlmService.aclose()` before process exit so buffered trace events are flushed on ephemeral Fargate teardown.

---

## Development Runbook

All commands are executed from the workspace root:

```bash
# Fetch due feeds, write the article ledger, and analyze claims
npx nx run hermes-worker:ingest-articles

# Cluster events, synthesize descriptions/actors, score, reconcile, link, and thread
npx nx run hermes-worker:build-events

# Probe every configured feed without writing to the database
npx nx run hermes-worker:audit-sources

# Requeue stale article claims and apply event/thread lifecycle transitions
npx nx run hermes-worker:maintain-events

# Check database connectivity, schema, queue depth, and stale claims
npx nx run hermes-worker:healthcheck

# Run worker test suite (Pytest with coverage)
npx nx test hermes-worker

# Run Ruff linter
npx nx lint hermes-worker

# Format code with Ruff
npx nx run hermes-worker:format

# Sync Python virtual environment dependencies via uv
npx nx run hermes-worker:sync
```
