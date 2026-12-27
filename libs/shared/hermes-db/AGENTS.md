# Hermes DB (`libs/shared/hermes-db`)

Foundational asynchronous persistence library providing SQLAlchemy 2.0 models, PostGIS spatial queries, and pgvector HNSW indexing. Run all Nx commands from the workspace root using project `hermes-db`.

## 1. Invariants

- **Unidirectional Dependency**: Never import anything from consumer applications (`apps/hermes-api`, `apps/hermes-worker`, `apps/hermes`).
- **Engine & Config IoC**: Never read `.env` or `os.environ` inside `src/hermes_db/`. Consumer applications validate environment variables and pass connection URLs into `init_db(db_url)` (Alembic's `migrations/env.py` is the only allowed standalone resolver).
- **Domain Logic Boundary**: Do not introduce business workflows, LLM prompting, or ingestion pipelines here.
- **Statement Caching & Binary Vector Codecs**: Always pass `connect_args={"statement_cache_size": 0}` to `create_async_engine` to maintain compatibility with PgBouncer transaction pooling in Neon Serverless, and register binary `pgvector` codecs (`register_pgvector_on_engine` in `src/hermes_db/pgvector_codecs.py`).
- **Direct Coordinate Projection**: Project coordinates via `ST_X` and `ST_Y` directly inside SQL queries rather than deserializing WKB geometry objects on the client.
- **Typed Map Row Contract**: `get_events_by_bbox` and `get_map_events` return `MapEventRow`, a structural protocol describing the labeled row (`Event`, `latitude`, `longitude`, `thread_name`). SQLAlchemy types rows positionally, so the services cast query results to the protocol at the boundary; consumers import `MapEventRow` instead of redeclaring the shape.
- **Migrations Only**: Every schema change goes through Alembic. Never use raw DDL or `Base.metadata.create_all()`; never edit an already-applied revision.
- **Transaction Boundaries**: Core query functions and domain services never call `session.commit()`, using `await session.flush()` when generated IDs are needed; only cache/timeline/reset persistence (`GeocodeCacheService.save_geocode_result`, `EventTlService`, and `reset_local_schema`) commits directly.

## 2. Tunables

- Verification derivation: `compute_verification` and `_origin_key` in `libs/shared/hermes-db/src/hermes_db/queries/events/verification.py`
- Similarity & read queries: `cosine_distance` thresholds in `libs/shared/hermes-db/src/hermes_db/queries/events/assignment.py` and `libs/shared/hermes-db/src/hermes_db/queries/events/relationships.py`
- Event writes & assessments: `EventUpdate`, `EventAssessment`, `update_events`, and `write_event_assessments` in `libs/shared/hermes-db/src/hermes_db/queries/events/write.py` (importance scoring formula and tier cutoffs live in `apps/hermes-worker/src/hermes_worker/services/event_scoring.py`)
- Event lifecycle: `DEFAULT_STALE_HOURS` and `DEFAULT_ARCHIVE_HOURS` in `libs/shared/hermes-db/src/hermes_db/queries/events/lifecycle.py`
- Thread lifecycle: `THREAD_DORMANT_DAYS`, `THREAD_ENDED_DAYS`, and `THREAD_IMPORTANCE_HALF_LIFE_HOURS` in `libs/shared/hermes-db/src/hermes_db/services/thread.py`
- Merge policy: survivor rules, `merge`, and set-based `apply_merges` in `libs/shared/hermes-db/src/hermes_db/queries/events/merge.py`; pair thresholds live in `apps/hermes-worker/src/hermes_worker/services/pair_score.py`
- Vector index parameters: `m` and `ef_construction` (`halfvec_cosine_ops`) in `libs/shared/hermes-db/src/hermes_db/models/events/event.py`, `libs/shared/hermes-db/src/hermes_db/models/articles/article.py`, and `libs/shared/hermes-db/src/hermes_db/models/events/thread.py`

## 3. Domain Triggers (Code Modifications Only)

- **When modifying schemas, connection pooling, spatial queries, or vector indexes**: Inspect `src/hermes_db/session.py`, `src/hermes_db/models/`, and `migrations/env.py`.
