# Hermes — Production Architecture & System Design

This document details the production architecture, cloud infrastructure topology, data pipelines, and design rationale for **Hermes**.

---

## 1. High-Level Production Topology

Hermes is deployed as a resilient, cost-optimized multi-cloud system spanning **Vercel**, **Amazon Lightsail**, **AWS ECS Fargate (ARM64)**, and **Neon Serverless PostgreSQL**.

```mermaid
flowchart TD
    subgraph ClientLayer["Client and Edge Layer (Vercel)"]
        User["End User Browser"]
        VercelEdge["Vercel SSR (Node.js Runtime)\napps/hermes • hermes-eight-inky.vercel.app"]
        ClerkAuth["Clerk Authentication\nSession Management and JWT"]
    end

    subgraph ApiLayer["API Serving Layer (Amazon Lightsail • ap-southeast-2)"]
        LightsailApi["FastAPI REST Service\napps/hermes-api (Nano Container • Port 8000)"]
    end

    subgraph BatchLayer["Autonomous Ingestion Layer (AWS ap-southeast-2)"]
        EventBridge["Amazon EventBridge Scheduler\n(ingest-articles 1h / build-events 1h / maintain-events 1d)"]
        ECR["Amazon ECR\nv1/hermes-worker (linux/arm64)"]
        Fargate["AWS ECS Fargate (hermes-cluster / hermes-worker)\n0.25 vCPU • 0.5 GB RAM • Ephemeral CLI"]
        CloudWatch["Amazon CloudWatch Logs\n/ecs/hermes-worker"]
    end

    subgraph DataLayer["Persistence Layer (Neon Serverless PostgreSQL 16)"]
        PgBouncer["PgBouncer Connection Pooler\nTransaction Pooling (Port 5432/6543)"]
        PostGIS["PostGIS 3.4 Spatial Engine\nGeometry(POINT, 4326) • GiST Index"]
        PgVector["pgvector Extension\nhalfvec(2048) • HNSW Index"]
        Relational["Relational Tables\nevents, articles, article_labels,\narticle_families, event_members,\nevent_relationships, cluster_decisions,\nthreads, event_timelines, sources,\ngeocode_cache, chat checkpoints"]
    end

    subgraph ExternalServices["External Intelligence and Inference APIs"]
        RSSFeeds["Global News Feeds\nRSS / Atom / News Sitemaps"]
        GDELT["GDELT 2.0 Doc API\nGlobal Event Database"]
        Nominatim["OpenStreetMap Nominatim\nToken-Bucket Rate Limited (1 req/s)"]
        Wikipedia["MediaWiki REST API\nHistorical Archive Querying"]
        Tavily["Tavily Search API\nExternal News Fallback (opt-in)"]
        LiteLLM["LiteLLM Inference Router"]
        Mistral["Primary LLM:\nmistral/ministral-8b-latest"]
        NvidiaNim["Fallback LLM & 2048-dim Embeddings:\nFallback: nvidia_nim/openai/gpt-oss-20b\nEmbeddings: EMBED_MODEL (Cohere / NVIDIA NIM)"]
        Langfuse["Langfuse Observability\nTraces, Spans and Cost Tracking"]
    end

    %% User interactions
    User -->|"HTTPS / WebGL Map Interactions"| VercelEdge
    VercelEdge -->|"Server-Side Auth Validation"| ClerkAuth
    User -->|"Direct REST Queries (/events/*, /threads/*, /events/tl, /chat)"| LightsailApi

    %% API to Database
    LightsailApi -->|"asyncpg / SQLAlchemy 2.0 + psycopg Checkpointer"| PgBouncer

    %% API to AI & Wikipedia
    LightsailApi -->|"Timeline & Chat Inference"| LiteLLM
    LightsailApi -->|"Historical Article Search"| Wikipedia
    LightsailApi -->|"Optional Web Fallback"| Tavily
    LightsailApi -->|"Historical Node Geocoding"| Nominatim

    %% Worker Execution
    EventBridge -->|"RunTask Trigger"| Fargate
    ECR -.->|"Image Pull"| Fargate
    Fargate -->|"Logs & Telemetry"| CloudWatch
    Fargate -->|"Source Polling"| RSSFeeds
    Fargate -->|"Event Discovery"| GDELT
    Fargate -->|"Embeddings & Event Extraction"| LiteLLM
    Fargate -->|"Location Resolution"| Nominatim
    Fargate -->|"Batch Upserts & Lifecycle Decay"| PgBouncer

    %% Database internals
    PgBouncer --> PostGIS
    PgBouncer --> PgVector
    PgBouncer --> Relational

    %% LLM routing & Observability
    LiteLLM --> Mistral
    LiteLLM -.->|"Failover / Embeddings"| NvidiaNim
    LiteLLM -.->|"Traces & Spans (opt-in)"| Langfuse
```

---

## 2. Infrastructure & Hosting Topology

### A. Frontend Application (`apps/hermes`)
- **Hosting Platform**: **Vercel** (`apps/hermes` deployed at [`hermes-eight-inky.vercel.app`](https://hermes-eight-inky.vercel.app)).
- **Runtime**: Server-Side Rendering (SSR) running on the Vercel Node.js runtime via `@react-router/node`.
- **Authentication**: **Clerk** integration via `@clerk/react-router`. Root middleware (`clerkMiddleware`) and `rootAuthLoader` evaluate Clerk session state server-side in [`app/root.tsx`](../apps/hermes/app/root.tsx), `/auth/*` redirects signed-in users to `/map`, and `/map` inspects `userId` via `getAuth` (`{ userId: userId ?? null }`) without forcing a server-side redirect.
- **Client Rendering**: Mapbox GL JS WebGL canvas runs strictly in client contexts behind dynamic lazy-load boundaries (`React.lazy` + `Suspense`), shielding browser globals (`window`, WebGL context) from Node.js SSR evaluation.
- **Client Data Synchronization**: Communicates directly with `hermes-api` using `@tanstack/react-query` and `axios` to load the gzipped world snapshot (`GET /api/v1/events/snapshot`), falling back to `/api/v1/events/bbox` and `/api/v1/events/relationships` if needed.

### B. REST API Service (`apps/hermes-api`)
- **Hosting Platform**: **Amazon Lightsail Container Services** (`hermes-api`, Nano tier in `ap-southeast-2` / Sydney).
- **Runtime & Boot**: Python 3.14 + Uvicorn running FastAPI with a single worker on `API_PORT` (default `8000`). The container startup command (`apps/hermes-api/Dockerfile`) runs `alembic upgrade head` before starting `uvicorn`.
- **Read & Synthesis Contract**: The API service executes zero background jobs, schedulers, or ingestion loops. It serves read-optimized spatial/relationship queries and on-demand AI workloads:
  1. High-frequency spatial bounding-box and relationship queries (`GET /api/v1/events/bbox`, `GET /api/v1/events/relationships`), merge-aware event details (`GET /api/v1/events/{id}`), and narrative story threads (`GET /api/v1/threads/*`).
  2. On-demand causal timeline synthesis (`POST /api/v1/events/tl/{id}`) that discovers historical antecedents and generates causal DAGs.
  3. Conversational RAG (`POST /api/v1/chat`) streamed over Server-Sent Events, resolved to an event, viewport, or global scope.
- **Checkpoint Memory & Guards**: Conversation memory is keyed per `thread_id` via LangGraph, using `AsyncPostgresSaver` backed by a health-checked `psycopg_pool.AsyncConnectionPool` (`min_size=0`, `max_size=5`, `max_idle=120`, `prepare_threshold=0`, `check=AsyncConnectionPool.check_connection`) to recover cleanly from Neon idle SSL disconnects (falling back to process-local `InMemorySaver` on failure). `ChatGuards` (rate limit, token budget, concurrency semaphore) are process-local.
- **CORS Handling**: Handlers in [`core/errors.py`](../apps/hermes-api/src/hermes_api/core/errors.py) explicitly inject access headers (`_cors_headers(request)`) to prevent Starlette `ExceptionMiddleware` from masking application exceptions behind browser CORS errors.
- **Graceful Degradation**: If external LLM API credentials are not provisioned, spatial and event retrieval endpoints remain operational, while timeline synthesis and chat return explicit `503` responses.

### C. Ingestion & Lifecycle Worker (`apps/hermes-worker`)
- **Hosting Platform**: **AWS ECS Fargate** in **Sydney (`ap-southeast-2`)**, running Task Definition `hermes-worker` on ECS cluster `hermes-cluster` (`hermesWorkerExecutionRole`, egress-only security group `hermesworker-sg` with Auto-assign public IP enabled).
- **Compute Sizing**: `0.25 vCPU` and `0.5 GB RAM` (`512 MB`) running a `linux/arm64` (AWS Graviton) container image hosted in the private **Amazon ECR** repository `v1/hermes-worker`. Sensitive credentials (`DB_PASSWORD`, `LLM_API`, `EMBED_API`, Langfuse keys) are injected from **AWS Secrets Manager** (`prod/hermes/worker`).
- **Scheduling & Task Tuning**: Three **Amazon EventBridge Scheduler** rules trigger ECS `RunTask` executions with JSON `containerOverrides` for `ingest-articles` (hourly), `build-events` (hourly), and `maintain-events` (daily). Production Task Definition Revision 2 (`hermes-worker:2`) configures `LLM_MODEL_KWARGS` (`enable_thinking: false`) and `LLM_REQUEST_TIMEOUT_SECONDS=45` for NVIDIA NIM stability.
- **Ephemeral Run-and-Die Execution Model**:
  - The container entrypoint (`apps/hermes-worker/Dockerfile`) runs `alembic upgrade head` before executing the worker command under [`db_lifespan()`](../apps/hermes-worker/src/hermes_worker/core/lifespan.py).
  - [`advisory_lock()`](../libs/shared/hermes-db/src/hermes_db/locks.py) handles closed idle Neon connections gracefully on `pg_advisory_unlock` so successful jobs do not exit with status `1` (lock keys live in [`jobs/locks.py`](../apps/hermes-worker/src/hermes_worker/jobs/locks.py)).
  - Upon completion, the container flushes Langfuse telemetry, disposes pools, and exits (`0` or `1`); stdout/stderr stream to **Amazon CloudWatch Logs** under `/ecs/hermes-worker`.

### D. Persistence Layer (`libs/shared/hermes-db`)
- **Hosting Platform**: **Neon Serverless PostgreSQL 16**.
- **Extensions**:
  - `postgis`: Enables geospatial operations (`Geometry(POINT, 4326)`), R-tree GiST indexing, and native SQL spatial filtering (`ST_Within`, `ST_MakeEnvelope`).
  - `pgvector`: Enables dense vector storage using 16-bit half-precision floats (`halfvec(2048)`) and HNSW index traversal for sub-15ms approximate nearest-neighbor search.
- **Deferred Embeddings**: `articles.embedding`, `events.embedding`, and `threads.embedding` use SQLAlchemy `deferred=True`, keeping the ~4 KB vectors out of ordinary entity reads (map snapshot, bbox, ledger) and reducing DB→API network transfer. Services that need vectors select the column explicitly.
- **Connection Management**:
  - Async driver: `asyncpg` via SQLAlchemy 2.0 AsyncEngine, with binary `pgvector` codecs (`vector`, `halfvec`, `sparsevec`) registered on every connection via [`pgvector_codecs.py`](../libs/shared/hermes-db/src/hermes_db/pgvector_codecs.py).
  - Pooled through Neon's built-in **PgBouncer** proxy (transaction pooling); `hermes-worker` narrows its pool to `pool_size=2`, `max_overflow=3`.
  - To prevent transaction-pooling errors with prepared statements, engines are instantiated with `connect_args={"statement_cache_size": 0}`.
  - Schema alterations are managed strictly through **Alembic** migrations.

---

## 3. Ingestion Worker & Staged Pipeline

The worker executes a staged pipeline across separately scheduled commands with PostgreSQL advisory locking per mutating command ([`apps/hermes-worker/docs/architecture.md`](../apps/hermes-worker/docs/architecture.md)):

```mermaid
flowchart LR
    EventBridge["Amazon EventBridge\n(ingest / build / maintain)"] -->|"ecs:RunTask"| Fargate["Hermes Worker (Fargate)"]
    Fargate --> Lifespan["db_lifespan()\ninit_db -> close_db"]
    Lifespan --> Jobs["jobs/stages/runner.py\nordered stages + advisory lock"]
    Jobs --> Neon[("Neon PostgreSQL\n(PostGIS + pgvector)")]
    Jobs --> AI["LiteLLM routes\nlabel / judge / describe /\nrelationship / thread"]
    Jobs --> Nom["OSM Nominatim\n1 req/s"]
```

### 3.1 Command Surface

| Command | Schedule | Stages & Purpose |
| :--- | :--- | :--- |
| `ingest-articles` | hourly | `INGEST -> ANALYZE`: Sync `sources.json`, fetch due RSS/Google News/GDELT feeds, write the canonical ledger, transiently fetch `FULL_TEXT` bodies, label, embed (`halfvec(2048)`), and assign syndication families. |
| `build-events` | hourly | `CLUSTER -> DESCRIBE -> SCORE -> RECONCILE -> THREAD -> RELATIONSHIP`: Cluster labeled articles into incident events, synthesize headlines/actors, compute `importance_score`, merge duplicate events, group story threads, and classify cross-event relationships. |
| `maintain-events` | daily | `REQUEUE_CLAIMS -> EVENT_LIFECYCLE -> THREAD_LIFECYCLE -> MAINTENANCE`: Requeue stale claims, transition event/thread lifecycles, reconcile aggregate counters, prune retention windows, and check consistency. |
| `healthcheck` | on demand | `HEALTHCHECK`: Read-only connectivity, schema, queue depth, and stale-claim probe. |

All four scheduled commands plus standalone utilities (`audit-sources`, `reset-db`) are implemented. `audit-sources` is a read-only feed probe without database access. There is no feature flag and no parallel legacy path.

### 3.2 Work Queue and Execution Record

- `articles.ingest_status` tracks the work queue: `NEW → ANALYZING → LABELED → CLUSTERED`, with `REJECTED` (gated out at `LABEL` or `GATE`) and `FAILED` as terminal states.
- Claims use `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED) … RETURNING`, bounded by `ARTICLE_CLAIM_BATCH_SIZE` (`50`).
- An abandoned `ANALYZING` claim older than `ARTICLE_CLAIM_STALE_MINUTES` (`30`) is requeued by `maintain-events`; exhausted attempts (`ARTICLE_MAX_ATTEMPTS = 3`) become `FAILED`.
- There is no run-telemetry table. The execution record is the exit code, structured stage logs, and article claim fields (`claimed_at`, `claimed_by`, `attempt_count`, `last_error`).
- Stages own their transaction boundaries. DB query modules and worker/event domain services flush without committing (with `GeocodeCacheService.save_geocode_result` on `ctx.geocode_session` and `EventTlService` in `hermes-api` as explicit commit exceptions); a stage crash before commit leaves the claim recoverable.

### 3.3 Bounded Work and Memory

- The Fargate task has 0.25 vCPU and 512 MB RAM. Feeds, articles, transient bodies, and LLM prompts are processed in bounded batches.
- Network calls are rate-limited: Nominatim at 1 req/s, plus per-route LLM/embedding token buckets (`RPM_LIMIT`, `EMBED_RPM_LIMIT`).
- LLM stages reserve calls against `MAX_LLM_CALLS_PER_RUN` (`160`). `ANALYZE` stops cleanly on exhaustion and releases remaining claims for the next run.

### 3.4 Grounded Geocoding Shield

LLMs never generate coordinates. They return normalized location names, which [`GeocodingService`](../libs/shared/hermes-ai/src/hermes_ai/services/geocoding.py) resolves through OpenStreetMap Nominatim. The service enforces a 1 req/s token bucket, caches results in `geocode_cache`, deduplicates in-flight requests, and stores unresolvable names as negative cache entries (`latitude=NULL`, `longitude=NULL`) to prevent repeated outbound calls.

---

## 4. Verification, Unified Importance Scoring & Relationships

Hermes computes one authoritative, deterministic `importance_score` (0–100, `SCORE_VERSION = "score-v2"`) in [`services/event_scoring.py`](../apps/hermes-worker/src/hermes_worker/services/event_scoring.py) from each event's active syndication-deduplicated members, impact, verification, and age, persisting results via [`queries/events/write.py`](../libs/shared/hermes-db/src/hermes_db/queries/events/write.py).

### 4.1 Verification & Syndication Independence

[`compute_verification`](../libs/shared/hermes-db/src/hermes_db/queries/events/verification.py) groups articles by `ArticleFamily` (title/body SimHash or cosine `>= 0.97` within 36 hours) and publisher `origin_group` so wire reprints count as a single independent origin:
- `CONFIRMED` (`1.00`): `>= 2` independent origins AND `>= 1` member has `certainty == CONFIRMED`.
- `CORROBORATED` (`0.85`): `>= 2` independent origins without `CONFIRMED` certainty.
- `SINGLE_SOURCE` (`0.75`): `1` independent origin.
- `CONFLICTING` (`0.50`): any member reports `certainty == DISPUTED`.

### 4.2 The Scoring Formula & Selection Tiers

$$\text{base} = 100 \times \left( 0.40 \times \text{strength} + 0.30 \times \text{impact} + 0.15 \times \text{verify} + 0.15 \times \text{quality} \right)$$

$$\text{freshness} = e^{-\frac{\text{age\_hours}}{\text{half\_life}}}, \quad \text{score} = \text{base} \times \text{freshness}$$

- **Source Strength ($\text{strength}$)**: $\min(1.0, \sum(\max \text{credibility per family}) / 9.0)$ with `TIER_1 = 3.0`, `TIER_2 = 2.0`, `TIER_3/4 = 1.0`.
- **Impact Level ($\text{impact}$)**: `CRITICAL = 1.0`, `MAJOR = 0.8`, `MODERATE = 0.55`, `MINOR = 0.3`.
- **Reporting Quality ($\text{quality}$)**: $\text{clamp}(1.0 - 0.15 \times (5 - \text{specificity}) - 0.10 \times (5 - \text{consequence}), 0.5, 1.0)$.
- **Impact-Calibrated Exponential Decay**: `age_hours` anchors on `latest_published_at or event_time` with half-lives of **72h** (`CRITICAL`), **54h** (`MAJOR`), **36h** (`MODERATE`), and **24h** (`MINOR`).
- **Cap & Breaking Override**: `SINGLE_SOURCE` scores are capped at **`65.0`**. If `age_hours <= 2.0`, `impact` is `CRITICAL` or `MAJOR`, any member is `BREAKING`, and post-cap `score >= 35.0`, `select_tier()` forces `PRIMARY` visibility.
- **Selection Tiers (`±5.0` Hysteresis)**: Initial cutoffs are `PRIMARY >= 50.0`, `FILLER 22.0–50.0`, `DROP < 22.0` (`DROP` events are hidden from public API queries). Events transition `ACTIVE -> STALE` after **96 hours** without new reporting and `STALE -> ARCHIVED` after **240 hours (10 days)**; new members reactivate `STALE` events to `ACTIVE`.

### 4.3 Cross-Event Relationships & Story Threads

- **Pairwise Relationships**: `RelationshipStage` links active/stale events within `10` days using vector similarity, shared actors, and entity overlap, persisting `CAUSED`, `FOLLOW_UP`, `REACTION`, and `RELATED` edges in `event_relationships` (and triggering guarded `SAME_INCIDENT` auto-merges when warranted).
- **Actors**: `DescribeStage` extracts structured `STATE`/`ORGANIZATION`/`PERSON`/`GROUP` actors (`Event.actors`), geocoding cross-border actor home coordinates via Nominatim.
- **Story Threads**: `ThreadStage` groups developing and topical arcs into `threads` (`ACTIVE -> DORMANT` at 7 days, `-> ENDED` at 30 days) using batched scoring and single-transaction persistence before pairwise relationship discovery.

---

## 5. Spatial Query & WebGL Viewport Synchronization

The live dataset is small enough to ship as a single world snapshot: roughly 440 active events and 160 relationship edges, regenerated by the hourly `build-events` worker. `@hermes/map` therefore fetches the complete snapshot on mount, refreshes it every 15 minutes, and lets Mapbox cluster/cull locally; panning never issues a network request. The bbox endpoints remain available as viewport-scoped fallbacks.

```mermaid
sequenceDiagram
    autonumber
    participant UI as Mapbox GL Canvas (apps/hermes)
    participant Store as Zustand (useMapStore)
    participant Hook as TanStack Query (useMapSnapshot)
    participant Api as FastAPI (hermes-api)
    participant DB as PostGIS (Neon PostgreSQL)

    Note over Hook: Session mount (and every 15 min)
    Hook->>Api: GET /api/v1/events/snapshot
    Api->>DB: Active events + pairwise edges (2 queries)
    Note over DB: Filters ACTIVE, non-DROP, non-merged, located events
    DB-->>Api: Event rows with ST_X/ST_Y + MapRelationshipView edges
    Note over Api: Pre-serialize + gzip once, cache ~60 s
    Api-->>Hook: 200 gzip JSON + ETag (≈95 KB) / 304 Not Modified
    Hook->>UI: Populates events-source and relationship sources once
    UI->>Store: User pans/zooms -> onMoveEnd() updates viewport
    Note over UI: Mapbox clusters, culls, and renders locally — zero requests per pan
```

### Spatial Optimization Decisions

1. **World Snapshot & Local Culling**: `GET /events/snapshot` returns every active, non-`DROP`, non-merged event with coordinates plus every edge whose endpoints are both in the snapshot. The frontend stores it under a stable TanStack Query key (`['map-snapshot']`, 15 min stale time, 15 min background refresh, no window-focus refetch). Mapbox performs clustering, viewport culling, and zoom-level styling on the client, removing the per-pan request amplification of exact-bbox query keys.
2. **Pre-Serialized Gzip + ETag**: The API serializes the snapshot once, compresses it with gzip, and keeps the bytes in an in-process cache for 60 s. Responses carry `ETag`, `Cache-Control: public, max-age=300, stale-while-revalidate=3600`, and `Vary: Accept-Encoding`; `If-None-Match` revalidation returns `304`. Global `GZipMiddleware` compresses the remaining JSON endpoints.
3. **Direct Coordinate Projection**: Rather than serializing and transmitting Well-Known Binary (WKB) geometry objects from PostgreSQL and parsing them on the client, the query executes `ST_X(Event.location)` and `ST_Y(Event.location)` directly in the SQL select projection.
4. **GPU Canvas Layers**: Event pins, 50 km same-story pin collapse (`hermes-story-pin-count`), category-weighted density heatmaps (`hermes-density-*`), clusters (`hermes-clusters`, `hermes-cluster-count`), relationship great-circle arcs and low-zoom country corridors (`hermes-relationship-arcs`, `hermes-relationship-arcs-active`), partner rings, actor vectors/anchors, and citation rings render as Mapbox GL WebGL layers rather than DOM markers (`new mapboxgl.Marker()`). Floating overlays (`EventPopup`, `ClusterList` story dossier, `ConnectionPanel`, `StoryPanel`) handle accessible drill-down.
5. **Decoupled Viewport State**: Viewport coordinates, selected events, cited rings, and the relationship toggle (`showRelationships`) live in [`useMapStore`](../libs/map/src/lib/store/store.ts), while active thread IDs synchronize cleanly via URL `?thread=<id>`. The viewport now drives HUD telemetry, chat scope, and local filtering only; it no longer determines the data fetch.

---

## 6. Causality Timeline Synthesis Engine

When an analyst clicks an active event on the map and requests historical lineage, [`apps/hermes-api`](../apps/hermes-api) initiates an on-demand historical timeline synthesis (`POST /api/v1/events/tl/{id}`):

```mermaid
flowchart TD
    Start(["Analyst Requests Timeline: POST /api/v1/events/tl/{id}"]) --> CheckCache{"Cached Timeline\nExists in DB?"}
    
    CheckCache -->|"Status == READY (and not force_refresh)"| ReturnCache["Return Cached Timeline DAG"]
    CheckCache -->|"Status == GENERATING"| ReturnGenerating["Return HTTP 200 (Status: GENERATING)"]
    CheckCache -->|"No / Stale"| SetGenerating["Set Status = GENERATING in event_timelines"]

    SetGenerating --> AnalyzeHeadline["AiService: Analyze Event Headline\nEvaluate historical worthiness & derive search terms"]
    AnalyzeHeadline --> WikiSearch["Wikipedia REST API Search\nFind primary historical article"]
    
    WikiSearch --> SubpageEnumeration["Enumerate Timeline Subpages\nExtract section prose across historical events"]
    SubpageEnumeration --> AiExtract["AiService: Extract Historical Milestones\nSynthesize ordered nodes & causal relationships"]
    
    AiExtract --> GeoNom["GeocodingService\nResolve coordinates for historical nodes"]
    GeoNom --> TerminalNode["Append Terminal Node\nLink last historical node to Current Breaking Event ('led to')"]
    
    TerminalNode --> SaveDb["Persist to Neon: event_timelines\nNodes & Edges stored as JSONB with status = READY"]
    SaveDb --> ReturnDag(["Return Complete Timeline DAG (TlResponse)"])
```

### State Machine & Idempotency
- Status transitions (`GENERATING` $\rightarrow$ `READY` / `NO_CONTENT` / `FAILED`) are tracked in the `event_timelines` table.
- Concurrent requests received while an AI generation is active receive an immediate `GENERATING` status response, preventing redundant external API calls and token waste.
- Analysts can bypass cached graphs using `?force_refresh=true`.

---

## 7. Conversational RAG & Checkpoint Memory

`POST /api/v1/chat` answers questions about the map or global developments and streams the response over Server-Sent Events. Each request carries the new message, a `thread_id`, and an optional explicit `scope` (`event`, `viewport`, or `global`) plus live map `context` (`ChatMapContext`: `event_id`, `bbox`) for automatic planner scope inference.

```mermaid
sequenceDiagram
    autonumber
    participant UI as ChatPanel (@hermes/chat)
    participant API as FastAPI (/api/v1/chat)
    participant Guards as ChatGuards
    participant Engine as ChatEngine (hermes-ai)
    participant Retriever as DbChatRetriever
    participant DB as Neon PostgreSQL
    participant LLM as LiteLLM Router

    UI->>API: POST { message, thread_id, context, [scope] }
    API->>Guards: rate, budget, and concurrency preflight
    API-->>UI: text/event-stream
    Engine->>Engine: load thread messages
    Engine->>LLM: plan retrieval & resolve scope (history-aware)
    Engine->>Retriever: retrieve ranked evidence
    Retriever->>DB: hybrid lexical + semantic query
    DB-->>Retriever: events, articles, timelines
    Engine->>LLM: grounded answer with citations
    LLM-->>Engine: token stream
    Engine-->>UI: status / token / sources / done
```

- **Memory**: `ChatEngine` compiles a LangGraph `StateGraph` and checkpoints the `messages` channel per `thread_id`. At startup `hermes-api` opens a health-checked `psycopg_pool.AsyncConnectionPool` (`min_size=0`, `max_size=5`, `max_idle=120`, `prepare_threshold=0`, `check=check_connection`) for `AsyncPostgresSaver` (`CHECKPOINT_DB_URL` or `DB_*`) and runs `setup()`, falling back cleanly to process-local `InMemorySaver` if PostgreSQL checkpoint setup fails.
- **Retrieval**: `DbChatRetriever` opens a short-lived session, runs hybrid full-text + pgvector retrieval, and closes the session before generation. Tavily is consulted when local coverage is thin or stale; failures degrade to local-only answers.
- **Guards**: Per-client rate limiting, a daily token budget, and a concurrency semaphore live in `ChatGuards`. They are process-local and reset on restart, matching the single-worker deployment.
- **Citations**: The `sources` SSE event carries registry `marker` values for `@hermes/chat` citation rendering and `useMapStore.citedEvents`, while `done` returns the resolved `scope` and finalized `answer` (with normalized citation brackets). Clicking `EXPLORE` in `EventPopup` pins an event to `ChatContextBar`; closing the panel aborts an active stream, marks it `cancelled`, and keeps the client transcript, while clearing the conversation generates a new `thread_id`.

---

## 8. Model Routing, Failover & Geocoding Resiliency

The intelligence layer ([`hermes-ai`](../libs/shared/hermes-ai)) provides unified model orchestration and defense mechanisms:

| Capability | Primary Engine | Fallback Engine | Rationale |
| :--- | :--- | :--- | :--- |
| **Worker Pipeline & Timelines** | `LLM_MODEL` (e.g. `mistral/ministral-8b-latest`) + optional worker overrides (`LABEL_*`, `JUDGE_*`, `DESCRIBE_*`, `RELATIONSHIP_*`, `THREAD_*`) and `LLM_MODEL_KWARGS` | Optional `LLM_MODEL_1` (e.g. `nvidia_nim/openai/gpt-oss-20b`) | High-throughput structured JSON extraction with automatic failover on network timeouts or Pydantic `ValidationError` (supports `enable_thinking: false` kwargs for reasoning models). |
| **Chat Answer & Planning** | `CHAT_MODEL` / `PLAN_MODEL` (defaults to `LLM_MODEL`, typically Mistral) | Optional `CHAT_MODEL_1` / `PLAN_MODEL_1` | History-aware retrieval planning, dynamic scope inference, and grounded streaming answer generation. |
| **Vector Embeddings** | `EMBED_MODEL` (2048-dim provider, e.g. `cohere/embed-v5.0-pro` or `nvidia_nim/...`) | Optional `EMBED_MODEL_1` | Produces 2048-dimensional dense semantic vectors for ANN deduplication and retrieval, with provider-specific `input_type`/encoding translation in `hermes-ai`. |
| **Geocoding** | OpenStreetMap Nominatim | Local Negative Cache | Token-bucket rate-limited (1 req/s) with a 120-second circuit breaker cooldown on persistent HTTP 429s. |

### Schema-Level Validation Failover
When an LLM returns HTTP 200 with syntactically valid JSON that fails Pydantic schema validation (e.g. missing required enum fields or misformatted relations), [`LlmService`](../libs/shared/hermes-ai/src/hermes_ai/services/llm.py) catches the `ValidationError` and automatically retries the prompt against the secondary fallback model.

### LLM Observability & Tracing (Langfuse)
Hermes instruments LLM operations using the **Langfuse Python SDK v3** (`langfuse>=3.0.0`) within `libs/shared/hermes-ai`. Observability is strictly **opt-in** and activates automatically when both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are provisioned in the application environment.

| Span Identifier | Component | Purpose |
| :--- | :--- | :--- |
| `article-label` | `LabelExtractor.label` | Captures batch article classification, claims, entities, and locations. |
| `event-judge` | `PairJudge.decide` | Records gray-band article-to-event clustering judgments. |
| `event-merge-judge` | `PairJudge.decide_merge` | Records gray-band duplicate-event merge decisions. |
| `event-consolidate` | `PairJudge.consolidate` | Same-occurrence consolidation helper (currently inactive in `build-events`). |
| `event-describe` | `DescribeExtractor.describe` | Measures event headline, summary, and actor extraction. |
| `event-relationship` | `RelationshipExtractor.classify` | Traces cross-event relationship classification and `SAME_INCIDENT` checks. |
| `thread-assign` | `ThreadAssigner.assign` | Traces story thread matching and creation naming. |
| `tl-analyze` | `TlExtractor.analyze` | Records headline triage evaluation and Wikipedia query generation. |
| `tl-extract` | `TlExtractor.extract` | Measures Wikipedia prose extraction, milestone node structuring, and causal edge linking. |

- **Telemetry Architecture**: `LlmService` registers the Langfuse SDK client singleton on startup. Extractor methods use the `@observe(as_type="span", ...)` decorator to create spans without manual context propagation; chat calls reuse the same `LlmService` client.
- **Privacy Controls**: All `@observe` spans configure `capture_input=False` and `capture_output=False`, and `LANGFUSE_MASK_CONTENT=true` scrubs sensitive text attributes before export.
- **Teardown Flush Guarantee**: On process or task shutdown, `LlmService.aclose()` invokes `get_client().flush()`. This synchronous drain ensures zero trace loss in ephemeral compute contexts like AWS Fargate.
- **Context Filtering**: Traces include service-level metadata tags (`["hermes-api", ENV]` or `["hermes-worker", ENV]`), allowing engineers to filter and analyze production vs. local executions within the Langfuse console.

---

## 9. Failure Modes, Tradeoffs & Operational Boundaries

| Scenario | Impact | Mitigation Strategy |
| :--- | :--- | :--- |
| **API Restart or Redeploy** | Process-local `ChatGuards` (rate/budget counters) reset; when PostgreSQL checkpointing falls back to `InMemorySaver`, server chat memory resets too. | `AsyncPostgresSaver` persists `thread_id` checkpoints when reachable; `@hermes/chat` keeps its transcript in `localStorage` and starts fresh threads cleanly. |
| **Nominatim 429 Rate Limiting** | OpenStreetMap blocks excessive request volumes. | `NominatimResilienceManager` enforces a 1 req/s token bucket, in-flight request deduplication, exponential backoff with `Retry-After` parsing, and a 120-second circuit breaker. |
| **LLM Provider Outage** | External inference API becomes unavailable or credentials expire. | `hermes-api` catches client initialization errors and returns `HTTP 503` for timeline synthesis and `/api/v1/chat` (`CHAT_UNAVAILABLE`) while keeping spatial map queries fully operational. |
| **PgBouncer Transaction Pooling** | Prepared statement conflicts across pooled connections. | SQLAlchemy async engines instantiate with `connect_args={"statement_cache_size": 0}` across both API and Worker processes. |
| **SSR WebGL Hydration Mismatch** | Mapbox GL attempts to access `window` or WebGL context on the Node.js server. | Map container is isolated behind `React.lazy` and dynamic imports inside `apps/hermes/app/routes/map.tsx`. |
| **Langfuse Misconfiguration / Outage** | Telemetry endpoint unavailable or API keys omitted. | Tracing is opt-in and fully non-blocking. If credentials are missing or Langfuse is unreachable, LLM extraction and timeline synthesis continue with zero interruption. |

---

## 10. CI/CD & Deployment Workflows

Continuous Integration and Continuous Deployment are automated via GitHub Actions:

- [`.github/workflows/ci-cd.yml`](../.github/workflows/ci-cd.yml):
  - **Triggers**: Pushes and pull requests to `master` and `dev`.
  - **Validate Job**: Sets up Node.js 22 and Python 3.14 via `uv`, installs dependencies with `npm ci` and `uv sync --frozen`, then runs `npm run lint` (ESLint + Ruff) and `npm test` (Vitest + Pytest).
  - **Deploy Fan-Out**: On a push to `master` only, the `deploy-worker`, `deploy-frontend`, and `deploy-api` jobs run in parallel after validation and call the reusable workflows below.
- [`.github/workflows/cd-worker.yml`](../.github/workflows/cd-worker.yml):
  - **Triggers**: `workflow_call` from `ci-cd.yml` or manual dispatch.
  - **Path Filters**: Runs only when changes touch `apps/hermes-worker/**`, `libs/shared/hermes-db/**`, `libs/shared/hermes-ai/**`, `libs/shared/utils/py/**`, `pyproject.toml`, `uv.lock`, or the workflow itself.
  - **Tasks**: Authenticates to AWS (`ap-southeast-2`), logs into private Amazon ECR (`v1/hermes-worker`), builds the production target of `apps/hermes-worker/Dockerfile` for `linux/arm64` via QEMU/Buildx, pushes `:latest` plus `:<git-sha>` tags, and registers an updated ECS task definition revision merging `CFG_*` secrets and non-sensitive `HERMES_WORKER_PROD_ENV` settings while preserving Secrets Manager references.
- [`.github/workflows/cd-api.yml`](../.github/workflows/cd-api.yml):
  - **Path Filters**: `apps/hermes-api/**`, `libs/shared/hermes-db/**`, `libs/shared/hermes-ai/**`, `libs/shared/utils/py/**`, `pyproject.toml`, `uv.lock`, or the workflow itself.
  - **Tasks**: Builds the production Docker target, streams the image to Lightsail `hermes-api` in `ap-southeast-2` with `lightsailctl`, builds `containers.json` by combining non-secret GitHub Secrets (`CFG_*`), optional `HERMES_API_PROD_ENV`, and sensitive keys fetched from AWS Secrets Manager (`prod/hermes/api`, masked via `::add-mask::`), and deploys with `--query 'containerService.{state:state,url:url,version:nextDeployment.version}'` to avoid printing environment values in CI logs.
- [`.github/workflows/cd-frontend.yml`](../.github/workflows/cd-frontend.yml):
  - **Path Filters**: `apps/hermes/**`, `libs/shared/ui-components/**`, `libs/shared/util-types/**`, `libs/map/**`, `package.json`, `package-lock.json`, or the workflow itself.
  - **Tasks**: Injects the `HERMES_PROD_ENV` secret into `apps/hermes/.env.production`, runs `vercel build --prod`, and deploys the prebuilt artifact to Vercel.
