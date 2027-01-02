# `hermes-db`

Shared asynchronous persistence library for Hermes. It defines the SQLAlchemy 2.0 models, PostGIS geometry, pgvector HNSW indexes and binary codecs, module-level query functions (`queries/`), domain services (`services/`), PostgreSQL advisory locks, and Alembic migrations used by both `hermes-api` and `hermes-worker`.

## Responsibilities

- Own the database schema as the single source of truth across 11 ORM models: `Source`, `Article`, `ArticleLabel`, `ArticleFamily`, `Event`, `EventMember`, `EventRelationship`, `ClusterDecision`, `Thread`, `EventTl`, and `GeocodeCache`.
- Provide async query modules (`queries/articles/*`, `queries/events/*`, `queries/sources.py`) and services (`services/*`) for ingestion queues, article analysis, syndication families, event clustering, verification, bulk event assessment/column writes, story threads, non-destructive merges, pairwise event relationships, hybrid search, timelines, maintenance/retention, local schema resets, and geocode caching.
- Initialize the engine and session factory from a URL supplied by the consumer, register binary `pgvector` codecs, and expose session-level PostgreSQL advisory locks (`advisory_lock`).
- Apply every schema change through Alembic.

The library never reads `.env` files or `os.environ`. Consumers validate configuration and call `init_db()` at startup. Alembic's `migrations/env.py` is the only standalone resolver.

## Models

| Model | Table | Notes |
| :--- | :--- | :--- |
| `Source` | `sources` | Publisher/feed configuration, provider/fetch policy, health tracking, soft-disabled via `is_active`. |
| `Article` | `articles` | Ingestion ledger & `FOR UPDATE SKIP LOCKED` queue, canonical URL identity, SimHash digests, deferred `halfvec(2048)` embedding. |
| `ArticleLabel` | `article_labels` | Structured factual extraction per article (`is_event`, `certainty`, `severity`, `specificity`, `consequence`, `entities`, `locations`). |
| `ArticleFamily` | `article_families` | Wire/syndication copy groupings anchored to a representative article to prevent duplicate corroboration. |
| `Event` | `events` | Denormalized incident aggregate with `geometry(POINT, 4326)`, deferred `halfvec(2048)` embedding, `importance_score`, `selection_tier`, `actors` JSONB, and merge redirects (`merged_into_id`). |
| `EventMember` | `event_members` | Historical membership join table enforcing at most one current event per article (`is_current`). |
| `EventRelationship` | `event_relationships` | Directed typed edges (`CAUSED`, `FOLLOW_UP`, `REACTION`, `RELATED`) between distinct events with unordered-pair uniqueness. |
| `ClusterDecision` | `cluster_decisions` | Pairwise LLM judge cache keyed by deterministic `pair_hash` across clustering, merges, threads, and relationships. |
| `Thread` | `threads` | Persistent topic/developing story groupings with deferred `halfvec(2048)` centroids, `importance`, and `ACTIVE`/`DORMANT`/`ENDED` status. |
| `EventTl` | `event_timelines` | One-to-one historical causality DAG stored as JSONB `nodes`/`edges`, `tl_summary`, and `event_version` column (cleared on merge victims; not yet validated at read time). |
| `GeocodeCache` | `geocode_cache` | Normalized location-name cache; `NULL` coordinates act as a negative cache. |

All `datetime` columns map to `TIMESTAMPTZ`, and application code writes aware UTC. `Event.articles`, `Event.memberships`, and `EventRelationship` relations use `lazy="raise"`; read paths must eager-load explicitly.

## Query Modules & Services

### Query Modules (`src/hermes_db/queries/`)

| Module | Focus |
| :--- | :--- |
| `articles/article.py` | URL existence checks, ledger insertion, analysis projections (`AnalysisArticle`, `ArticleLedgerRow`), embeddings, and finalization. |
| `articles/family.py` | Syndication family creation, candidate lookup, and batch Postgres-side cosine similarity matching (`find_embedding_matches`). |
| `articles/label.py` | `ArticleLabel` lookup and idempotent upsert per prompt version. |
| `articles/queue.py` | `FOR UPDATE SKIP LOCKED` claim acquisition (`claim_for_analysis`), mark/fail/release, stale-claim requeuing, and status counts. |
| `events/read.py` | Read-side queries (world snapshot, map bbox, FTS, redirect-aware event detail, relationship counts, `get_events_with_members`, `active_event_states`, `MapEventRow`). |
| `events/assignment.py` | Unclustered article loading and batched ANN + country-blocked candidate recall (`load_clustering_batch`), `member_hash`, and `create_events`. |
| `events/lifecycle.py` | Deterministic `ACTIVE -> STALE -> ARCHIVED` transitions and stale embedding pruning (`purge_archived_embeddings`). |
| `events/membership.py` | Member attachment/detachment (`assign_members`), `member_attributes`, origin/count aggregation, centroid updates (`recompute_many`), and `member_hash` tracking. |
| `events/merge.py` | Non-destructive duplicate event merging (`merge` and set-based `apply_merges`), relationship repointing, timeline invalidation, and redirect chain resolution. |
| `events/relationships.py` | Batched relationship candidate recall (`batch_neighbor_candidates`), similarity/hash checks, `upsert_relationships`, bbox edge projection, and event detail links. |
| `events/verification.py` | Independent origin-group derivation (`compute_verification`) and `VerificationStatus` classification. |
| `events/write.py` | Generic partial `Event` column updates (`EventUpdate`, `update_events`) and bulk score/tier assessment persistence (`EventAssessment`, `write_event_assessments`). |
| `sources.py` | Prefetched `sources.json` catalog sync, due-source selection, and fetch health tracking. |

### Services & Infrastructure (`src/hermes_db/services/`, `locks.py`, `pgvector_codecs.py`)

| Module / Class | Focus |
| :--- | :--- |
| `ClusterDecisionService` (`cluster_decision.py`) | Single and batched (`get_many` / `save_many`) `pair_hash` lookup and persistence for cached LLM judgments. |
| `GeocodeCacheService` (`geocode.py`) | First-write-wins geocode cache with negative-cache semantics (commits directly on upsert). |
| `MaintenanceService` (`maintenance.py`) | Count reconciliation, consistency drift reporting, and retention purges. |
| `reset_local_schema` (`reset.py`) | Guarded local database schema/extension reset helper (`DROP`/`CREATE` PostGIS + pgvector). |
| `SearchService` (`search.py`) | Hybrid lexical + semantic retrieval with RRF, scope filters, coverage classification, and context hydration for chat. |
| `ThreadService` (`thread.py`) | Story thread CRUD, single and batched candidate scoring (`batch_ranked_candidates`), importance recomputation, and `ACTIVE`/`DORMANT`/`ENDED` lifecycle. |
| `EventTlService` (`tl.py`) | Timeline creation, status transitions, generated-graph persistence, and deletion (commits directly per state transition). |
| `advisory_lock` (`locks.py`) | Session-level PostgreSQL advisory lock context manager (`pg_try_advisory_lock` / `pg_advisory_unlock`). |
| `register_pgvector_on_engine` (`pgvector_codecs.py`) | Registers asyncpg binary encoders/decoders for `vector`, `halfvec`, and `sparsevec` on engine connection creation. |

`queries.events.read.get_events_by_bbox` and `get_map_events` return the `MapEventRow` protocol (`Event`, `latitude`, `longitude`, `thread_name`). SQLAlchemy types result rows positionally, so the labeled attributes are asserted once at the query boundary and shared with `hermes-api` projections instead of being redeclared per consumer.

## Session Lifecycle

```python
from hermes_db import advisory_lock, close_db, get_db, init_db

await init_db("postgresql+asyncpg://user:pass@host/hermes", pool_size=5, max_overflow=10)
# FastAPI: session = Depends(get_db)
await close_db()
```

`init_db()` creates an `AsyncEngine` with `pool_pre_ping=True`, `statement_cache_size=0` (required for PgBouncer transaction pooling), and configurable `pool_size` / `max_overflow`, registers binary `pgvector` codecs via `register_pgvector_on_engine(engine)`, and binds `AsyncSessionLocal`. `get_db()` yields an `AsyncSession` and rolls back on exceptions.

## Migrations

The chain is linear: 28 revisions from root `2ec3541646e8` to head `219faff153a6`. Recent revisions introduced typed cross-event relationships (`33ae8a869e4e`, creating `event_relationships`) and structured actor extraction (`219faff153a6`, adding `events.actors`).

```bash
npx nx run hermes-db:makemigrations -- -m "<message>"
npx nx run hermes-db:migrate
```

Never edit an applied revision or use `Base.metadata.create_all()`.

## Commands

```bash
npx nx lint hermes-db
npx nx test hermes-db
npx nx run hermes-db:format
```

## Related Docs

- [`AGENTS.md`](AGENTS.md) — invariants and tunables.
- [`docs/architecture.md`](docs/architecture.md) — schema, query design, migration chain, and ADRs.
