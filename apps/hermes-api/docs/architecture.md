# Hermes API — Architecture & Design Rationale

This document details the architectural decisions, design tradeoffs, execution pipelines, and production characteristics of [`apps/hermes-api`](../README.md).

---

## 1. Application Role & Architectural Boundaries

`hermes-api` is the REST API, conversational RAG service, and on-demand historical timeline synthesis engine of Project Hermes. It serves as the read-optimized bridge connecting PostgreSQL/PostGIS persistence to client applications ([`apps/hermes`](../../hermes), [`libs/map`](../../../libs/map), and [`libs/chat`](../../../libs/chat)).

### Key Architectural Decisions ("The Why")

- **Scheduler Isolation**:
  - *The Why*: In production, the API runs as a managed container service on **Amazon Lightsail**. Executing background ingestion loops, RSS polling, or score decay inside the API process causes Python `asyncio` event-loop starvation during network-intensive scraping spikes.
  - *The Boundary*: `hermes-api` executes **zero background schedulers or ingestion loops**. All RSS feed harvesting, embedding generation, and time decay are isolated to [`apps/hermes-worker`](../../hermes-worker). This lets the API boot rapidly and scale without lock contention.
  - *Memory & process-local guards*: Chat conversation checkpoints prefer `AsyncPostgresSaver` initialized during FastAPI lifespan (`settings.checkpoint_db_url`) and fall back to process-local `InMemorySaver` on failure. `ChatGuards` (rate limit, token budget, concurrency semaphore) remain in process memory and reset on restart.
- **Externalized Persistence Layer**:
  - *The Why*: Maintaining ORM models across multiple backend packages invites schema drift and disjoint migration trees.
  - *The Boundary*: All SQLAlchemy 2.0 ORM models (`Event`, `Article`, `ArticleLabel`, `ArticleFamily`, `EventMember`, `EventRelationship`, `ClusterDecision`, `Thread`, `EventTl`, `Source`, `GeocodeCache`) and Alembic migrations reside exclusively in [`libs/shared/hermes-db`](../../../libs/shared/hermes-db). `hermes-api` imports models and services directly and never declares local ORM schemas.
- **Strict Dependency Injection**:
  - Route handlers in [`api/v1/`](../src/hermes_api/api/v1) never instantiate database sessions directly; they consume `AsyncSession` and service dependencies via FastAPI `Depends()` (`get_db`, `get_map_snapshot_service`, `get_tl_service`) and call query functions in `hermes_db.queries.events`. This decouples request routing from persistence mechanics and allows test mocking via `dependency_overrides`.

---

## 2. Spatial Query Pipeline

The world snapshot endpoint (`GET /api/v1/events/snapshot`) is the primary map data path. It returns all active, located events and the relationship edges between them in a single gzip-compressed payload. `@hermes/map` fetches it on mount, refreshes it every 15 minutes, and lets Mapbox cull/cluster locally, so panning generates no API traffic. The bounding-box endpoints (`GET /api/v1/events/bbox`, `GET /api/v1/events/relationships`) remain as viewport-scoped fallbacks.

```mermaid
sequenceDiagram
    autonumber
    participant Client as WebGL Client (@hermes/map)
    participant API as FastAPI (hermes-api)
    participant Cache as MapSnapshotCache (in-process)
    participant Read as queries.events.read (hermes-db)
    participant Rel as queries.events.relationships
    participant PostGIS as PostGIS (Neon PostgreSQL)

    Client->>API: GET /api/v1/events/snapshot (If-None-Match: W/"...")
    API->>Cache: get_or_build(snapshot_service)
    alt cached payload is fresh (< 60 s)
        Cache-->>API: pre-serialized body + gzip bytes + ETag
    else cache miss or expired
        Cache->>Read: get_map_events(db, limit=5001)
        Read->>PostGIS: Active, located, non-merged, non-DROP events
        Note over PostGIS: Direct projection: ST_X(location) as lon, ST_Y(location) as lat
        PostGIS-->>Read: Rows (Event fields + lon, lat + thread name)
        Cache->>Rel: relationships_for_event_ids(db, ids, require_both=True)
        Rel->>PostGIS: Edges whose endpoints are both in the snapshot
        PostGIS-->>Rel: MapRelationshipView rows
        Note over Cache: Derive relationship_count, serialize once, gzip
    end
    alt If-None-Match matches the current ETag
        API-->>Client: HTTP 304 Not Modified
    else payload is new
        API-->>Client: HTTP 200 gzip JSON + ETag + Cache-Control
    end
```

### Performance & Memory Mechanics

1. **Sub-10ms Spatial Index Scan (Fallback)**: When a client opts into viewport-scoped fetching, PostGIS executes an R-tree search over the spatial GiST index (`idx_events_location`), testing candidate geometries using `ST_Within(location, ST_MakeEnvelope(west, south, east, north, 4326))`.
2. **Direct Coordinate Projection**: Rather than deserializing Well-Known Binary (WKB) geometry objects in Python, the query projects `ST_X(Event.location)` and `ST_Y(Event.location)` directly in SQL. This strips binary geometry deserialization overhead and transmits native floating-point coordinates directly to Pydantic serialization.
3. **Filtered Read Set**: Viewport queries exclude merged events (`merged_into_id IS NULL`), `DROP`-tier events, and inactive statuses (`status = 'ACTIVE'`), keeping payloads bounded.
4. **Viewport Actors & Relationship Links**: `GET /api/v1/events/bbox` and `GET /api/v1/events/` attach `relationship_count` per event via `read.relationship_counts` and extracted `actors` (`EventActorItem[]`). `GET /api/v1/events/relationships` (registered before `/{event_id}`) returns cross-event `MapRelationshipEdgeResponse` edges (with `source_country_code` / `target_country_code`) for events intersecting the bounding box (`limit` default `400`, max `1000`), and `GET /api/v1/events/{event_id}` follows `merged_into_id` redirect chains and includes `actors`, connected `EventRelationshipItem` links, and articles with `family_id`.
5. **World Snapshot & HTTP Caching**: `GET /api/v1/events/snapshot` executes two SQL queries (active map events, then edges whose endpoints are both in that set), derives `relationship_count` from the edge list instead of a third query, and caps the payload at 5,000 events / 10,000 edges (`truncated` flags overflow). `MapSnapshotService` serializes and gzips the response once, caches the bytes in-process for 60 s, and serves it with `ETag`, `Cache-Control: public, max-age=300, stale-while-revalidate=3600`, and `Vary: Accept-Encoding`; matching `If-None-Match` requests return `304`. Global `GZipMiddleware` compresses the remaining JSON responses. Snapshot and bbox reads project through the shared `MapEventRow` contract in `hermes_db.queries.events.read` (including `country_code`), and because `Event.embedding` is deferred, the ~4 KB vector is never fetched from Postgres for these reads.

---

## 3. Timeline Engine Orchestration Pipeline

The timeline synthesis endpoint (`POST /api/v1/events/tl/{event_id}`) constructs an on-demand historical causal DAG linking past historical events to the current breaking incident:

```mermaid
sequenceDiagram
    autonumber
    participant Client as Frontend (TlPanel)
    participant API as FastAPI (/events/tl/{id})
    participant DB as EventTlService (hermes-db)
    participant AI as AiService (hermes-ai)
    participant Wiki as MediaWiki REST API
    participant Geo as GeocodingService (Nominatim)

    Client->>API: POST /api/v1/events/tl/{event_id}
    API->>DB: Check existing EventTl record
    
    alt Status == READY (and not force_refresh)
        DB-->>API: Return cached nodes & edges
        API-->>Client: HTTP 200 TlResponse (cached)
    else Status == GENERATING
        API-->>Client: HTTP 200 TlResponse (status="GENERATING")
    else Cache Miss or force_refresh=true
        API->>DB: Upsert EventTl with status="GENERATING"
        API->>AI: 1. Triage headline (analyze_tl_context)
        
        alt Not Historical / Routine News
            AI-->>API: is_tl_worthy=false
            API->>DB: Delete EventTl record
            API-->>Client: HTTP 200 TlResponse (status="NO_CONTENT")
        else Historical Context Warranted
            AI-->>API: is_tl_worthy=true + wiki_search_query
            API->>Wiki: 2. Search Wikipedia titles
            API->>Wiki: 3. Resolve index chronologies & fetch extracts (batch 50)
            Wiki-->>API: Plaintext prose extracts
            API->>AI: 4. Extract chronological nodes & causal edges
            AI-->>API: Extracted nodes + directed relationships
            
            loop Geocode Historical Milestones
                API->>Geo: 5. Grounded geocoding (check cache -> Nominatim)
                Geo-->>API: Resolved latitude & longitude
            end

            API->>DB: 6. Query current event coordinates (ST_X, ST_Y)
            DB-->>API: Event lat/lng
            Note over API: Terminal Stitching: Append breaking event as 'current-event' node<br/>Connect last historical milestone -> current event ('led to')
            API->>DB: 7. Persist complete DAG to event_timelines (status="READY")
            API-->>Client: HTTP 200 TlResponse (status="READY")
        end
    end
```

### Step-by-Step Processing Stages

1. **Intelligent Triage**: An LLM filter ([`TlExtractor.analyze`](../../../libs/shared/hermes-ai/src/hermes_ai/extractors/tl.py), invoked via `self._ai.client.timelines.analyze(event.ai_headline)` in [`TlService._exec_gen`](../src/hermes_api/services/tl_service.py)) inspects the headline to assess whether it represents a structural historical event (`is_tl_worthy`) and generates a targeted Wikipedia search query. This prevents API latency and token spend on transient, non-historical news.
2. **Wikipedia Index Resolution & Batch Extraction**:
   - [`wikipedia_service.py`](../src/hermes_api/services/wikipedia_service.py) queries the MediaWiki API.
   - If an index page is detected (e.g. chronological annual timelines), it enumerates and chronologically sorts sub-pages before retrieving extracts in bounded batches (`explaintext=1`, up to 50 pages per batch).
3. **Graph Synthesis**: LiteLLM processes the extracted prose into structured milestones (`date`, `headline`, `summary`) and directed causal relationships (`"led to"`, `"triggered"`, `"escalated"`).
4. **Grounded Geocoding Shield**: Extracted historical locations are geocoded using [`GeocodingService`](../../../libs/shared/hermes-ai/src/hermes_ai/services/geocoding.py) (backed by the PostgreSQL `geocode_cache` table and OpenStreetMap Nominatim with token-bucket rate limiting). The LLM is never permitted to fabricate coordinates.
5. **Terminal Node Stitching**:
   - The breaking event's coordinates are retrieved from PostGIS.
   - A terminal node (`id="current-event"`) is appended to the graph with its category color.
   - A synthetic edge connects the final historical milestone to the current event with the relationship `"led to"`.
6. **State Machine & Idempotency**:
   - Status transitions (`GENERATING` $\rightarrow$ `READY` / `NO_CONTENT` / `FAILED`) are tracked in the `event_timelines` table.
   - Concurrent requests received while an AI generation is in flight receive an immediate `GENERATING` status response, preventing redundant LLM inference passes.
   - Clients bypass cache by supplying `?force_refresh=true`.

---

## 4. Conversational RAG Pipeline (`POST /api/v1/chat`)

The chat endpoint answers natural-language questions about events in a selected scope and streams the answer over Server-Sent Events (SSE). Conversation turns are checkpointed per `thread_id` by LangGraph using `AsyncPostgresSaver` at startup (with `InMemorySaver` fallback if PostgreSQL setup fails); the client sends only the new message, `thread_id`, and an optional explicit `scope` or live `context` (`ChatMapContext`).

```mermaid
sequenceDiagram
    autonumber
    participant Client as @hermes/chat
    participant API as FastAPI (/api/v1/chat)
    participant Guards as ChatGuards (in-memory)
    participant Engine as ChatEngine (hermes-ai)
    participant CP as LangGraph Checkpointer
    participant Retriever as DbChatRetriever (hermes-api)
    participant Search as SearchService (hermes-db)
    participant LLM as LiteLLM Router
    participant Tavily as Tavily Search

    Client->>API: POST { message, thread_id, scope }
    API->>Guards: sliding-window rate check
    API->>Guards: reserve daily token budget
    API->>Guards: acquire concurrency slot
    alt preflight rejected
        Guards-->>API: ChatRateLimitExceeded / ChatBudgetExhausted / ChatBusy
        API-->>Client: HTTP 429/503 JSON (+ Retry-After)
    else admitted
        API-->>Client: 200 text/event-stream
        API->>Engine: stream(message, thread_id, scope)
        Engine->>CP: load thread state
        Engine->>LLM: plan query (structured ChatPlan, history-aware)
        Engine->>Retriever: retrieve(query, scope, filters)
        Retriever->>Search: hybrid lexical + semantic retrieval
        Search-->>Retriever: ranked events + articles + timelines
        Retriever-->>Engine: evidence (session closed)
        opt coverage thin or recency stale, Tavily configured
            Engine->>Tavily: news search (8s timeout)
        end
        Engine->>LLM: grounded answer prompt + bound tools
        opt model calls retrieve_events or web_search
            Engine->>Retriever: retrieve additional evidence
            Engine->>Tavily: external search
            Engine->>LLM: answer with the expanded evidence
        end
        LLM-->>Engine: token stream
        Engine->>CP: persist messages for the thread
        Engine-->>API: status / token / sources / done
        API-->>Client: SSE frames
        API->>Guards: reconcile usage and release slot
    end
```

### Conversation Memory & Tools

- `ChatEngine` compiles a LangGraph `StateGraph` over `ChatState`, which extends `MessagesState`. Only `messages` survives between turns; per-turn channels (`plan`, `retrieval`, `web_results`, `extra_evidence`, `degraded`, `usage`) are reset by the plan node using `Overwrite`.
- The graph shape is `START -> plan -> retrieve -> (search | generate) -> [tools -> generate] -> finalize -> END`. The planner and answer model both read prior text turns from the checkpointed messages; assistant history has citation markers stripped.
- `thread_id` is the checkpointer key. `retry=true` removes the trailing user turn with `RemoveMessage` before re-running it.
- `retrieve_events` and `web_search` are bound only on the generation node. They return `Command` updates that append evidence to the graph state and answer the tool call. `ToolNode` turns tool failures into `ToolMessage`s, and the graph recursion limit is 12.
- The checkpoint saver is the persistence boundary. `Settings.checkpoint_db_url` always builds a psycopg connection string (using `CHECKPOINT_DB_URL` if set, or `DB_*` with `ssl` mapped to `sslmode`). At startup, `_open_checkpointer()` in [`main.py`](../src/hermes_api/main.py) creates a health-checked `psycopg_pool.AsyncConnectionPool[AsyncConnection[DictRow]]` (`min_size=0`, `max_size=5`, `max_idle=120`, `prepare_threshold=0`, `check=AsyncConnectionPool.check_connection`), wraps it in `AsyncPostgresSaver(pool)`, and calls `await saver.setup()`—falling back to process-local `InMemorySaver` with a warning only if initialization fails. Pooling with connection health checks prevents stale idle Neon SSL disconnects from wedging subsequent chat turns.

### Scope Resolution & Retrieval

- Requests may provide an explicit `scope` (`event`, `viewport`, or `global`) and/or live `context` (`ChatMapContext`: `event_id`, `bbox`). When `scope` is omitted (the map overlay default), the planner resolves `viewport` by default whenever bounds are attached, `event` for questions that reference the attached event, and `global` only for explicit worldwide/out-of-view requests or when no map context is attached (viewport bounding boxes are split at the antimeridian when needed).
- `DbChatRetriever` bridges `hermes-ai`'s `ChatRetriever` protocol to `SearchService`. It opens a short-lived `AsyncSessionLocal` per retrieval, loads the ranked events plus linked articles and ready timeline nodes, then closes the session **before** answer generation starts. No database session is held during streaming.
- Lexical and semantic candidate branches are built directly over `Event` columns so the weighted `idx_events_fts` GIN index is used; semantic search uses the pgvector embedding column. Fusion uses reciprocal rank fusion with bounded recency/trending boosts. When the embedding call fails, retrieval degrades to lexical-only and reports `semantic_unavailable`.
- Tavily is consulted by the search node when local coverage is thin or recency-stale. The answer model may also call the `web_search` tool when the supplied evidence is insufficient. Failures degrade to a local-only answer with `web_unavailable`.

### SSE Contract

`POST /api/v1/chat` returns `text/event-stream` with `Cache-Control: no-cache`, `Connection: keep-alive`, and `X-Accel-Buffering: no`. Event order:

```text
status(accepted) -> status(planning) -> status(retrieving)
  -> [status(searching)] -> status(generating)
  -> [status(retrieving) | status(searching)] -> status(generating)
  -> token* -> status(finalizing) -> sources -> done
```

- Each `data:` payload carries a `type` matching the event name.
- `status.stage` is forwarded verbatim and drives the UI waiting label before the
  first token. Tool invocations re-emit `retrieving` or `searching` before the
  model resumes `generating`.
- `sources` contains only the sources actually cited, deduplicated in first-citation order, each carrying its registry `marker` so the client can resolve out-of-order citations.
- `done` reports the resolved `scope` plus provenance counts, coverage, usage, `web_used`, `degraded` flags, and the finalized `answer` (bare registered markers are wrapped in brackets before finalization).
- `error` is terminal and may replace `done` after the stream opens (`RETRIEVAL_FAILED`, `MODEL_TIMEOUT`, `STREAM_TIMEOUT`, `MODEL_FAILED`, `INTERNAL_ERROR`, `CHAT_BUSY`).
- Preflight failures (validation, rate, budget, concurrency, disabled chat) are JSON responses with the standard error envelope before the stream opens.
- Keepalive comments (`: keepalive`) are emitted at most every 10 seconds while a stage is pending. On disconnect the generator stops, closes the source iterator, releases the concurrency slot, and reconciles the budget with known usage.

### Guards and Kill Switch

All guards live in `ChatGuards` and are process-local, matching the single-worker Phase 1 deployment:

- **Per-client sliding window** keyed by a salted SHA-256 hash of the resolved client IP. `X-Forwarded-For` is trusted only when `TRUST_PROXY_HEADERS=true`.
- **Daily token budget** with a pre-planning reservation (`ceil(prompt_chars / 4) + CHAT_MAX_OUTPUT_TOKENS`) reconciled to reported usage, or to the estimate when usage is unavailable after generation starts. `CHAT_DAILY_TOKEN_BUDGET=0` disables accounting.
- **Concurrency semaphore** with a bounded queue wait. A timeout returns `503 CHAT_BUSY`.

`CHAT_ENABLED=false`, or missing chat model credentials, makes `ChatRuntime.from_settings` return `None`. The lifespan stores `None` in `app.state.chat_runtime`, every chat request returns `503 CHAT_UNAVAILABLE`, and the map and timeline endpoints continue to work. No frontend redeploy is required for this rollback.

---

## 5. Cloud Infrastructure & Production Hosting (Amazon Lightsail)

`hermes-api` is deployed as a managed container service on **Amazon Lightsail Container Services** (`hermes-api`).

```mermaid
flowchart TD
    subgraph ClientLayer ["Client & Edge Networking"]
        Client["WebGL Client (@hermes/map)"] -->|"HTTPS / TLS (Port 443)"| Edge["AWS Lightsail Edge Endpoint\nAuto TLS Certificate • AWS Shield DDoS Mitigation"]
    end

    subgraph LightsailPaaS ["Amazon Lightsail Container Service (Nano Tier)"]
        Edge -->|"Reverse Proxy Forward"| Container["hermes-api Container (Port 8000)\n0.25 vCPU (Shared) • 512 MB RAM\nUvicorn (1 Worker) • Python 3.14 + FastAPI"]
    end

    subgraph DataServices ["External Services & Persistence"]
        Container <-->|"TLS • pgvector/PostGIS (Port 5432)\nstatement_cache_size=0"| Neon[("Neon Serverless PostgreSQL\nConnection Pooler (PgBouncer)")]
        Container <-->|"MediaWiki REST API"| Wikipedia["Wikipedia API"]
        Container <-->|"Structured DAG & Chat Prompts"| LiteLLM["LiteLLM Router\nMistral • NVIDIA NIM"]
        Container <-->|"Reverse Geocoding (1 req/s)"| Nominatim["OSM Nominatim"]
        Container -.->|"OTLP Spans (opt-in)"| Langfuse["Langfuse Observability\n(Traces & Metrics)"]
    end

    subgraph CICD ["Automated CI/CD Pipeline (GitHub Actions)"]
        Commit["Push to master"] --> Validate["CI Validate (npm run lint & npm test)"]
        Validate --> CD["cd-api.yml Workflow"]
        CD -->|"lightsailctl stream"| Registry["Lightsail Container Registry"]
        Registry -->|"Blue/Green Rollout"| Container
    end
```

### Compute Sizing & Memory Mechanics ("The Why")

The production workload is hosted on the **Nano tier** (`0.25 vCPU`, `512 MB RAM`):

- **Single-Worker Concurrency (`--workers 1`)**:
  In [`Dockerfile`](../Dockerfile), the production entrypoint runs FastAPI on port `8000` under `uvicorn` (single process by default). Because FastAPI is built on `asyncio`, a single process handles 50–100 concurrent I/O-bound requests (database lookups, external HTTP calls) without blocking while eliminating multi-process memory duplication.
- **Strict Memory Envelope**:
  - *Baseline Idle Footprint*: ~160 MB (Python 3.14 runtime, FastAPI, Pydantic-core, SQLAlchemy 2.0, `asyncpg`, GeoAlchemy2).
  - *Fallback Viewport Queries (`GET /events/bbox`)*: Transmits native coordinate projections with transient Pydantic validation (~185 MB total).
  - *World Snapshot Cache (`GET /events/snapshot`)*: Holds the pre-serialized JSON (~0.6 MB) and gzip payload (~0.1 MB) per worker for 60 s, well within the baseline envelope.
  - *Peak Timeline Synthesis (`POST /events/tl/{id}`)*: Batch processing of 50 Wikipedia articles and causal DAG construction bursts memory to ~270 MB.
  - *Safety Buffer*: Leaves ~240 MB (47%) of unused RAM, guaranteeing stability against Linux Out-Of-Memory (`OOMKilled`) termination in an environment without host swap.

### Edge Ingress & Zero-Downtime Deployments

- **Managed Edge Ingress**: Incoming requests arrive via AWS's managed ingress gateway with automated TLS certificates and AWS Shield Standard DDoS mitigation. Port `8000` remains internal to the service container.
- **Health Gated Blue/Green Rollouts**:
  - The health check endpoint [`GET /`](../src/hermes_api/main.py) returns `{"message": "hermes is running..."}` (HTTP 200).
  - When a new deployment is triggered, Lightsail spins up the candidate container revision in parallel.
  - Only when the new revision satisfies the health check does the edge load balancer cut over live traffic, draining the old container with **zero dropped requests**.
  - If a container fails to boot or pass health checks, Lightsail cancels the rollout and leaves the existing deployment untouched.

### Secret Isolation & Dynamic CI/CD Pipeline

The deployment pipeline defined in [`.github/workflows/cd-api.yml`](../../../.github/workflows/cd-api.yml) builds and deploys to **Amazon Lightsail (`hermes-api`)** in `ap-southeast-2` while keeping sensitive credentials out of GitHub logs and plaintext env blobs:
- **GitHub + AWS Secrets Manager Merge**: Non-secret configuration (`ENV`, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `LLM_MODEL`, `LLM_MODEL_1`, `CHAT_ENABLED`, `CHAT_MODEL*`, `PLAN_MODEL*`, `CHAT_MODEL_KWARGS`, `PLAN_MODEL_KWARGS`, `LANGFUSE_HOST`, `LANGFUSE_MASK_CONTENT`) is injected from individual GitHub Secrets (`CFG_*`), optionally overlaid with `HERMES_API_PROD_ENV`, and merged with sensitive secrets retrieved from **AWS Secrets Manager (`prod/hermes/api`)** in `ap-southeast-2`. Every secret value fetched from Secrets Manager is masked via `::add-mask::`, and the workflow fails fast if Secrets Manager retrieval fails (only falling back to `aws lightsail get-container-services` / `get-container-service-deployments` if the assembled environment dict is empty).
- **Suppressed Deployment Output**: `aws lightsail create-container-service-deployment` passes `--query 'containerService.{state:state,url:url,version:nextDeployment.version}'` so deployment container environment JSON is never printed to workflow logs.
- **Direct Registry Streaming & Pre-Start Migration**: The workflow installs `lightsailctl`, builds [`Dockerfile`](../Dockerfile) (`--target production`), streams layers directly into Lightsail's container registry, and launches `alembic -c ../../libs/shared/hermes-db/alembic.ini upgrade head && uvicorn hermes_api.main:app --host 0.0.0.0 --port ${PORT:-8000}` (`API_PORT` defaults to `8000`).

### Neon PostgreSQL Integration (PgBouncer)

- **Transaction-Level Pooling**: Neon uses PgBouncer to manage serverless connection scaling.
- **Statement Cache Disabling**: `asyncpg` prepared statement caching conflicts with transaction-mode connection poolers. The application sets `connect_args={"statement_cache_size": 0}` in [`libs/shared/hermes-db`](../../../libs/shared/hermes-db).
- **Enforced SSL**: Outbound connections enforce encrypted communication (`query["ssl"] = "require"` in [`Settings.db_url`](../src/hermes_api/core/config.py)) whenever connecting to non-local database hosts.

---

## 6. CORS Exception Handling Architecture

In Starlette and FastAPI, custom exception handlers registered via `@app.exception_handler(...)` construct `JSONResponse` objects directly inside Starlette's `ExceptionMiddleware`.

```text
Incoming Request -> CORSMiddleware -> ExceptionMiddleware -> Route Handler
                                            │
                                            ▼ (Exception raised)
Custom Handler catches error -> constructs JSONResponse
                                            │
                                            ▼ (Bypasses outer CORSMiddleware headers)
                                    Raw Error Sent to Browser
                                            │
                                            ▼
                           Browser logs: "CORS Network Error"
```

### The Workaround (`_cors_headers`)
Because error responses can bypass outer `CORSMiddleware` header decoration, custom handlers in [`core/errors.py`](../src/hermes_api/core/errors.py) explicitly call `_cors_headers(request)`. When the incoming request includes an `Origin` header, `_cors_headers` injects:
- `Access-Control-Allow-Origin: <request Origin>`
- `Access-Control-Allow-Credentials: true`
- `Access-Control-Allow-Methods: *`
- `Access-Control-Allow-Headers: *`

This guarantees that browser clients can always inspect error details (such as `404 Not Found` or `422 Unprocessable Entity`) instead of receiving generic browser CORS errors.

---

## 7. Lifespan & Resilience Guarantees

- **Lifespan Management**: Application startup and teardown are governed by an `@asynccontextmanager` in [`main.py`](../src/hermes_api/main.py). Database connection pools are bound via `init_db()` on boot and cleanly closed via `close_db()` on SIGTERM/SIGINT.
- **Graceful LLM Degradation**: When `LLM_API` or `LLM_MODEL` credentials are missing at boot, the server logs a warning and remains operational for spatial queries. Any calls to `/api/v1/events/tl/{id}` fail gracefully with `HTTP 503 Service Unavailable`, preventing total service failure. Chat follows the same rule: `ChatRuntime.from_settings` returns `None` and `/api/v1/chat` responds `503 CHAT_UNAVAILABLE` without affecting the map.
- **Pure Asynchronous I/O**: Every I/O operation is strictly non-blocking:
  - Database access: `asyncpg` via SQLAlchemy 2.0 Async engine.
  - External HTTP: `httpx.AsyncClient` with timeouts.
  - LLM routing: Async LiteLLM client router.

---

## 8. Observability & Langfuse Tracing

`hermes-api` integrates **Langfuse v3** through `libs/shared/hermes-ai` to provide end-to-end trace observability, latency tracking, and LLM token usage monitoring.

```mermaid
flowchart LR
    Request["POST /api/v1/events/tl/{id}"] --> Analyze["@observe: tl-analyze\n(Headline Triage)"]
    Analyze --> Wiki["Wikipedia Search & Extract"]
    Wiki --> Extract["@observe: tl-extract\n(Causal DAG Synthesis)"]
    Extract --> Router["LiteLLM Router\n(Primary -> Fallback)"]
    Router -.->|"Async Batch Export"| Langfuse[("Langfuse Cloud / Host\n(Traces, Spans, Metrics)")]
```

### Architectural Decisions ("The Why")

1. **Process Singleton Registration**:
   The Langfuse SDK client is initialized within [`LlmService.__init__`](../../../libs/shared/hermes-ai/src/hermes_ai/services/llm.py) using `Langfuse(public_key=..., secret_key=..., base_url=...)` if `tracing_enabled=True`. This registers the SDK singleton for `@observe` decorators and establishes OpenTelemetry tracer plumbing without per-request allocation overhead.

2. **Instrumented Spans**:
   - `tl-analyze`: Generated by `TlExtractor.analyze`, measuring the latency and decision logic of event headline triage.
   - `tl-extract`: Generated by `TlExtractor.extract`, tracing Wikipedia prose analysis, milestone node structuring, and causal edge inference.
   - Both extractor spans explicitly configure `capture_input=False` and `capture_output=False` to prevent sensitive prompt content and raw text from persisting to telemetry backends. Chat planning and streaming calls execute through the same `LlmService` singleton under Langfuse masking.

3. **Opt-in Activation & Graceful Degradation**:
   Tracing is active only if both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are populated. In environments without Langfuse credentials, the system runs with zero tracing overhead. No exceptions are raised if telemetry endpoints are unreachable.

4. **Chat Content Masking**:
   Chat calls reuse the same `LlmService` client. When `LANGFUSE_MASK_CONTENT=true` (default), a key-based `mask` function redacts `input`, `output`, `content`, `messages`, `prompt`, `answer`, `snippet`, and `web_query`, and an export-stage `mask_otel_spans` hook scrubs raw OTel attributes such as `langfuse.observation.input/output`, `gen_ai.prompt`, and `gen_ai.completion`. Model names and timings remain observable.

5. **Guaranteed Flush on Lifespan Teardown**:
   FastAPI's lifespan shutdown sequence invokes `chat_runtime.aclose()` and `ai_service.aclose()`, delegating to [`HermesAi.aclose()`](../../../libs/shared/hermes-ai/src/hermes_ai/client.py) and `LlmService.aclose()`, which executes `get_client().flush()`. This drains in-flight span batches before Uvicorn shuts down the worker process, guaranteeing telemetry integrity during deployments or container recycling.
