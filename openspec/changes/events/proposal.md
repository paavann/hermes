# Proposal

## Why

The `build-events` pipeline has seven stages, but each stage reimplements the same plumbing: run-state counters, budget checks, pair hashes, event-side builders, decision-cache reads/writes, and merge/rescore/thread-recompute sequences. LLM calls, geocoding, and database writes are interleaved differently in every stage, transaction boundaries are inconsistent, and errors are sometimes swallowed. This duplication hides real defects:

- `CLUSTER` runs in waves, re-queries newly created events, geocodes inline, and creates a duplicate event for a budget-exhausted gray-band article.
- `THREAD` creates a new thread for a budget-exhausted gray-band event instead of deferring it.
- `DESCRIBE` ignores `EVENT_DESCRIBE_MAX_FAMILIES`, reloads events per batch, and geocodes inside its write transaction.
- `RECONCILE`, `THREAD`, `CONSOLIDATE`, and `RELATIONSHIP` use three different survivor rules and swallow per-item persistence failures.
- `RELATIONSHIP` imports a private entity helper from `pair_score` and loses cache entries when a batch write fails.

The pipeline should be lean: decide in memory and with external services first, then apply a bounded unit of work atomically. Shared concerns belong in one place.

## What Changes

- **Uniform two-phase stage execution**: every `build-events` stage performs reads, scoring, LLM adjudication, and geocoding before opening its write transaction, then commits all domain writes and decision-cache entries for its bounded unit of work in one transaction. A persistence failure rolls back the unit and fails the stage.
- **Shared decision infrastructure**: one versioned pair-hash module, one batched adjudication runner that handles per-stage limits, global LLM budget reservation, response parsing, deferral, and cache entries, shared event-side/entity helpers, and one merge application helper that rescores survivors and recomputes affected threads once.
- **Consistent budget deferral**: when a per-stage limit or the per-run LLM budget prevents adjudication, the affected item is deferred without creating a fallback duplicate: cluster articles stay unmapped, thread events stay unthreaded, and merge/relationship pairs stay separate. An attempted LLM failure still fails open per stage.
- **`CLUSTER` rewrite**: two phases in one stage (in-memory decision, then one bulk persistence transaction), a pure planner module, bulk `hermes-db` helpers, same-run cluster formation, no geocoding, no wave loop, and removal of `EVENT_CLUSTER_WAVE_SIZE`.
- **`DESCRIBE` rewrite**: honor `EVENT_DESCRIBE_MAX_FAMILIES`, keep LLM describe batches concurrent, move geocoding to a serialized resolver outside the write transaction, and apply each bounded round atomically.
- **`RECONCILE`, `THREAD`, `CONSOLIDATE`, `RELATIONSHIP` rewrites**: use the shared adjudication/cache/hash/merge helpers, apply decisions atomically, fix thread deferral, and remove duplicated helpers and swallowed errors.
- **`SCORE` unchanged**: its algorithm and per-page transaction are already lean and match the unit-of-work convention.
- **Canonical merge policy**: all merge paths use one survivor rule (highest current article count, then earliest `first_reported_at`, then lowest UUID) and one merge helper. This changes the `SAME_INCIDENT` tiebreak in `RELATIONSHIP`, which previously preferred higher `importance_score`; only equal-article-count merges are affected, and the canonical pin becomes the earlier report consistently across the pipeline.
- **Config**: remove `EVENT_CLUSTER_WAVE_SIZE` (agreed) and wire the existing `EVENT_DESCRIBE_MAX_FAMILIES` setting into describe (default stays `8`, so default behavior is unchanged). No scoring weights, thresholds, prompts, or recall queries change.
- **Stage order stays unchanged**: `CLUSTER → DESCRIBE → SCORE → RECONCILE → THREAD → CONSOLIDATE → RELATIONSHIP`.

## Capabilities

### New Capabilities

- `event-clustering`: bounded, window-scoped assignment of unmapped articles to events, including gray-band adjudication, in-memory new-cluster formation, budget deferral for existing-event and same-run pairs, atomic bulk membership persistence, and the cluster/describe responsibility boundary.
- `event-pipeline`: cross-stage execution contract for `build-events`: two-phase stage execution with atomic bounded units, consistent budget deferral, shared versioned decision caching, describe ownership of synthesized text and coordinates, and single-path merge effects.

### Modified Capabilities

- `event-deduplication`: adds deterministic survivor selection and unified atomic merge application across reconciliation, consolidation, and relationship handoff.

## Impact

- `apps/hermes-worker/src/hermes_worker/jobs/stages/events/` (all seven stage modules; `score.py` behavior unchanged)
- `apps/hermes-worker/src/hermes_worker/services/` (new shared helpers: clustering planner, pair hashes, adjudication runner, event views, merge effects, geocoding resolver; public entity compatibility in `pair_score.py`)
- `libs/shared/hermes-db/src/hermes_db/queries/events/assignment.py` (bulk event creation, batch similarities; remove `create_event`)
- `libs/shared/hermes-db/src/hermes_db/queries/events/membership.py` (bulk assignment, `recompute_many`; remove `add_member`)
- `libs/shared/hermes-db/src/hermes_db/queries/events/merge.py` (canonical survivor selector)
- `apps/hermes-worker/src/hermes_worker/core/config.py` (remove `EVENT_CLUSTER_WAVE_SIZE`)
- `apps/hermes-worker/README.md`, `apps/hermes-worker/AGENTS.md`, `apps/hermes-worker/docs/architecture.md`
- Worker and `hermes-db` tests for the rewritten stages and helpers
- No schema migration, no API/UI contract change, no dependency change.
- Runtime: fewer database round trips and commits per run, no external calls inside write transactions, fewer duplicate events/threads from budget exhaustion, and predictable deferral to the next run.
