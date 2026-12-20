# Design

## Context

The `build-events` pipeline runs seven stages in a fixed order: `CLUSTER → DESCRIBE → SCORE → RECONCILE → THREAD → CONSOLIDATE → RELATIONSHIP`. Every stage currently carries its own `_RunState`, budget counter, event-side builder, pair hash, cache read/write sequence, and merge/rescore/thread-recompute block. LLM calls, geocoding, and database writes are interleaved differently in each stage; transaction boundaries range from one commit per batch to one commit per pair; and several stages swallow persistence errors.

Constraints that shape this redesign:

- An event is the durable cluster identity: `articles.event_id` plus `event_members` is the mapping, and every downstream stage hangs off `events`. No new persisted cluster layer or stage.
- Stage order stays `CLUSTER → DESCRIBE → SCORE → RECONCILE → THREAD → CONSOLIDATE → RELATIONSHIP`.
- `hermes-db` query functions and domain services never commit; stages own transaction boundaries.
- Existing scoring weights, thresholds, vetoes, recall SQL, and adjudication prompts stay unchanged.
- The worker runs as a one-shot Fargate task at 0.25 vCPU / 512 MB, so bounded memory and round trips matter.
- This change is planning-only until approved; implementation follows `/opsx-apply`.

## Goals / Non-Goals

**Goals:**

- Give every stage the same shape: decide outside the write transaction, then apply one bounded unit of work atomically.
- Centralize adjudication batching, budget checks, pair hashing, decision caching, event-side formatting, entity compatibility, and merge effects.
- Defer budget-limited adjudications consistently instead of creating duplicate events or threads.
- Rewrite `CLUSTER` as an in-memory decision phase plus one bulk persistence transaction with no geocoding.
- Simplify `DESCRIBE`, `RECONCILE`, `THREAD`, `CONSOLIDATE`, and `RELATIONSHIP` around the shared infrastructure; keep `SCORE` behavior unchanged.

**Non-Goals:**

- No new `clusters` table, migration, or lifecycle.
- No stage reordering or new `BUILD_EVENTS` stage.
- No change to scoring weights, pair thresholds, vetoes, recall SQL, or prompts.
- No geocoding provider/rate-limit change; location coverage remains describe's responsibility.
- No retro-clustering of articles outside the lookback window.
- No API/UI contract or dependency change.

## Decisions

### 1. Uniform two-phase execution and bounded unit of work

Each stage performs all reads, scoring, LLM adjudication, and geocoding in a **decide** phase, then applies its writes in a single **apply** transaction. The bounded unit of work is:

| Stage | Bounded unit | Decide phase | Apply phase |
| --- | --- | --- | --- |
| `CLUSTER` | batch (`EVENT_CLUSTER_BATCH_SIZE`) | candidate recall, scoring, cache/LLM adjudication, in-memory cluster formation | bulk event/member/article writes, aggregate refresh, finalize fields, cache entries |
| `DESCRIBE` | round (bounded by batch size × concurrency window × remaining LLM calls) | load facts, concurrent LLM describe batches, fallback text, geocoding via resolver | update descriptions, locations, actors, coordinates, `member_hash`, version |
| `SCORE` | page (`EVENT_SCORE_PAGE_SIZE`) | load active states, compute scores | bulk score/tier update |
| `RECONCILE` | run | load recent events, prefilter and score pairs, cache/LLM gray adjudication | apply decided merges, survivor rescores, thread recomputes, cache entries |
| `THREAD` | run | rank candidates, auto-assign decisions, cache/LLM gray adjudication, plan new thread groups | create threads, assign events, cache entries |
| `CONSOLIDATE` | run | load thread states, cache/LLM allowed threads, plan occurrence groups | apply merges, survivor rescores, thread recomputes, cache entries |
| `RELATIONSHIP` | run | recall pairs, filter existing/cached, LLM classification | upsert relationships, guarded `SAME_INCIDENT` merges, survivor rescores, thread recomputes, cache entries |

*Why:* no LLM or geocoding call runs inside a database write transaction; all-or-nothing per bounded unit is easy to reason about; retry is safe because only eligible rows are selected and rolled-back work is reprocessed. It also removes the current mix of per-batch, per-pair, and per-group commits.

*Trade-off:* one persistence error fails and rolls back the whole bounded unit instead of being swallowed and continuing. Persistence errors are bugs or transient DB failures, not expected domain conditions; loud failure is preferable to half-applied merges or lost cache entries. Cache entries are committed in the same transaction as the outcome they justify, so a rollback never leaves a cached verdict whose action did not happen.

### 2. Shared adjudication runner and consistent budget policy

New `services/adjudication.py` centralizes the boilerplate currently repeated in five stages:

- Load cached decisions for a list of hashes before any LLM work.
- Split cached and uncached items; cap uncached items by the stage's remaining per-run limit.
- Batch items by the stage's configured batch size, reserve one `ctx.budget.reserve_llm_calls(1)` per batch, call the stage's AI method, and map responses by index.
- Classify each item as **decided** (cached or LLM returned), **attempted-failed** (LLM call returned `None` or omitted the index), or **deferred** (not attempted because the per-stage limit or global LLM call budget was exhausted).
- Record standard counters (`adjudication_cached`, `adjudication_calls`, `adjudication_failed`, `adjudication_missing`, `adjudication_deferred`, `decision_same`, `decision_different`) and return the items needing cache entries.

The caller still interprets decisions and chooses which outcomes are cacheable (for example, consolidation caches only clean `DIFFERENT` partitions, and relationship caches `SAME_INCIDENT`/rejected outcomes).

Budget deferral matrix:

| Condition | `CLUSTER` | `THREAD` | `RECONCILE` | `CONSOLIDATE` | `RELATIONSHIP` |
| --- | --- | --- | --- | --- | --- |
| Per-stage limit or global LLM budget stops adjudication | defer article (stays labeled/unmapped) | defer event (stays unthreaded; excluded from new-thread creation) | skip gray pair (events stay separate) | stop, defer remaining threads | apply collected decisions, defer remaining pairs |
| LLM call attempted but failed or omitted decision | fail open: form separate cluster | fail open: eligible for unmatched/new-thread path | skip pair, no cache | no merges for that thread, no cache | no link/merge, no cache |

*Why:* budget exhaustion is predictable and self-healing across runs; LLM failure is not, so deferring forever would stall work. This also fixes the current `THREAD` bug where undecided gray events fall through into new-thread creation.

### 3. Shared versioned pair hashes and decision cache

New `services/pair_hashes.py` owns all decision-key builders. The payload formats stay byte-for-byte compatible with today's keys so existing `cluster_decisions` rows remain reusable:

- cluster: `cluster|article_id|candidate_event_id|member_hash or none|prompt_version`
- merge: `merge|lower_id|higher_id|member_hash or none|member_hash or none|prompt_version` (events sorted by id)
- thread: `thread|event_id|thread_id|last_event_at ISO or none|prompt_version`
- consolidate: `consolidate|thread_id|event_id:member_hash or none|...|prompt_version`
- relationship: `rel|lower_id|higher_id|left_version_key|right_version_key|prompt_version`, where version key is `member_hash or v{version}` plus sorted actor keys when present

Each hash is SHA-256 over the joined payload. Prompt version changes invalidate old entries; decision domains stay isolated by namespace prefix. Cache reads happen in the decide phase, and cache entries are written inside the stage's apply transaction through `ClusterDecisionService.save_many`.

### 4. Shared event views and public entity compatibility

New `services/event_views.py` replaces the duplicated side builders:

- `event_pair_side(EventPairState, entities)` for `RECONCILE` and `CONSOLIDATE` (currently identical copies).
- `thread_event_side(ThreadEventSnapshot)` and `thread_side(ThreadMatch)` for `THREAD`.
- `relationship_event_side(RelationshipAnchorEvent)` for `RELATIONSHIP`.
- Shared actor-label formatting and event-entity union with actor name keys.

`pair_score._entities_compatible` becomes public `entities_compatible`, and `soft_match_count` moves beside it so `RELATIONSHIP` stops importing a private helper and duplicating soft-match logic. The clustering planner keeps its article/candidate side builders with the clustering types.

### 5. Single merge application path and canonical survivor policy

Add `merge.pick_survivor(left, right)` to `hermes_db/queries/events/merge.py` using one deterministic policy across all merge paths:

1. higher current `article_count`
2. earlier `first_reported_at`
3. lower UUID

New `services/event_merge.py` provides a merge-effects tracker used by `RECONCILE`, `CONSOLIDATE`, and `RELATIONSHIP`:

- Call `merge.merge(...)` for each planned merge inside the caller's apply transaction.
- Capture affected thread IDs from both events before merging.
- At finalize, resolve final survivor IDs, call `scoring.rescore` once per unique survivor, then `ThreadService.recompute` once per unique affected thread (rescore before recompute so thread aggregates see the new score).

*Behavior change requiring approval:* `RELATIONSHIP` previously broke equal-article-count ties using `importance_score`; `RECONCILE` and `CONSOLIDATE` used earlier `first_reported_at`. The shared policy keeps the earlier report and adds a deterministic UUID tiebreak. Expected effect: only merges where article counts are equal can choose a different survivor; the canonical pin becomes the original report consistently across paths. Importance still drives ranking, thread selection, and `DROP` tier checks, but no longer overrides report age in a merge tie.

### 6. `CLUSTER` rewrite: pure planner, two-phase execution, one transaction

- New pure planner `services/clustering.py` with `Attachment`, `NewCluster`, `GrayPair`, `ExistingPass`, `ClusterPass` and functions `plan_existing`, `resolve_existing`, and `plan_clusters`. It has no session, LLM, or clock, so clustering behavior is testable without mocks.
- In-memory provisional cluster representative is the seed article: virtual `EventCandidate` built from the seed's headline, fact, normalized entities, merged member locations, effective time, category, scope, and form. This matches what `create_event` copies today and avoids a silent quality change from a running centroid.
- New `assignment.get_batch_similarities(session, article_ids)` computes same-model article-to-article cosine similarities with one SQL self-join over the batch, avoiding loading 2048-dimension vectors into Python.
- Two-pass greedy formation: first pass over unmatched articles in effective-time order auto-attaches at `>= 0.80`, records gray pairs (`0.60–0.80`) capped at five per article and excludes those articles from the pool; adjudicate gray pairs; second pass applies the same decisions so gray `SAME` articles join and `DIFFERENT`/failed articles start their own clusters.
- Budget exhaustion defers both existing-event and same-run gray-band articles: they remain labeled and unmapped for the next run; no duplicate event is created. Attempted adjudication failure still falls back to a separate cluster.
- Persistence is one transaction using new bulk helpers `create_events`, `assign_members`, and `recompute_many`, plus one finalize update (clear `member_hash`, reactivate stale events, lower `first_reported_at`, set `latest_published_at`/`last_updated_at`). Remove the wave loop, `EVENT_CLUSTER_WAVE_SIZE`, `_match_wave_created`, `_PendingArticle`, `_RunState`, per-article exception swallowing, and inline geocoding.
- Cluster owns membership only. New events get member-derived `locations`, `location_name`, and `country_code` for candidate recall/vetoes, but `location` stays `NULL`; attachments do not merge locations or geocode; any membership change clears `member_hash` so `DESCRIBE` regenerates text, locations, and coordinates.
- Only existing-event adjudications are cached; provisional-cluster pairs are not saved because their event ID does not exist yet. Keep `EVENT_CLUSTER_WINDOW_DAYS` and the `since` filter so old news is never pulled into current events.

### 7. `DESCRIBE` rewrite: configured family cap, serialized geocoding, atomic rounds

- Honor `EVENT_DESCRIBE_MAX_FAMILIES` (default `8`) when slicing family facts sent to the prompt; the event `member_hash` still covers all selected family-representative members with facts. Default behavior is unchanged; a lower configured value shortens prompts.
- Keep the existing candidate selection (active/stale, unmerged, `member_hash IS NULL`, ordered by event time/latest published/first reported) and bounded rounds (`MAX_DESCRIBE_ROUNDS = 20`, `DESCRIBE_CONCURRENCY = 5`, `DESCRIBE_WINDOW_MULTIPLIER = 4` unchanged).
- Each round: select candidate IDs bounded by remaining LLM calls, load facts once, run describe batches concurrently, apply descriptions/fallbacks in memory, then resolve event and actor coordinates through a new `services/geocoding.py` `GeocodeResolver` that serializes access to the shared geocode cache session and dedupes lookups. All geocoding happens outside the write transaction.
- Apply the round in one transaction: reload events for the round once, apply description/fallback fields and resolved coordinates, set `member_hash`, increment `version` once per event, set `last_updated_at`, commit. Remove per-batch reloads/commits and inline geocoding.
- Preserve fallback text from member facts on LLM failure/missing description, actor extraction limits (`MAX_ACTORS = 6`, `MAX_ACTOR_GEOCODES = 3`, `MAX_LOCATIONS = 3`), and the rule that LLM coordinates are never accepted.

### 8. `SCORE` unchanged

`ScoreStage` already loads a page of active states, computes scores, bulk-updates the page, and commits per page. That matches the bounded-unit convention and needs no algorithm or transaction change. The shared merge-effects helper keeps rescoring survivors after merges so downstream stages see fresh importance and selection tiers.

### 9. `RECONCILE` rewrite

- Keep candidate recall, merge scoring, thresholds (`0.90`/`0.74`), and the `merge-v1` prompt unchanged. In `_candidate_pairs`, apply time/location prefilter before computing entity sets, family overlap, and cosine lookups; precompute per-event entity sets including actors once.
- Use shared pair hash, event views, adjudication runner, and cache helpers. Cached decisions apply as before; uncached gray pairs are capped by `EVENT_MERGE_LLM_PAIRS_PER_RUN`; undecided gray pairs are explicitly deferred and never merged or cached as `DIFFERENT`.
- Apply phase runs one transaction: iterate scored pairs, skip endpoints already merged, choose survivor with `pick_survivor` using live in-memory article counts, call the merge tracker, collect affected threads/survivors, save newly decided cache entries, finalize rescore/thread recompute once, commit. Persistence failures roll back the run and propagate.
- Remove `_RunState`, `_survivor`, `_event_side`, `_pair_hash`, and per-pair commit/exception swallowing.

### 10. `THREAD` rewrite

- Use shared event views, pair hash, adjudication runner, and cache helpers. Keep thresholds and constants unchanged (`THREAD_AUTO_THRESHOLD = 0.85`, `THREAD_GRAY_THRESHOLD = 0.70`, `MAX_GRAY_CANDIDATES = 3`, `MAX_NEW_THREADS_PER_RUN = 10`, `DEVELOPING_WINDOW_HOURS = 72`).
- Fix deferral: a pending gray event is assigned only when a `SAME` decision exists; if any of its gray pairs was deferred due to budget and no `SAME` decision exists, the event remains unthreaded and is excluded from new-thread creation. Attempted-failure pairs count as unmatched and remain eligible for new-thread grouping.
- Two-phase apply: compute auto assignments, gray assignments, and eligible new-thread groups before the write transaction; in one transaction create new threads, assign all auto/LLM/group assignments via `ThreadService.assign_events`, save cache entries, and commit. Remove per-group try/except swallowing and `_RunState`.

### 11. `CONSOLIDATE` rewrite

- Keep thread-state loading, per-thread LLM consolidation, `CONSOLIDATION_MIN_CONFIDENCE = 0.60`, country guard, and clean-partition `DIFFERENT` cache rule unchanged.
- Use shared event views, thread hash, cache helpers, and the adjudication runner with batch size 1 and `EVENT_CONSOLIDATE_LLM_THREADS_PER_RUN` as the thread limit.
- Collect planned occurrence groups and merges across all allowed threads before writing; stop at the thread limit or global LLM budget and defer remaining threads.
- Apply phase runs one transaction: for each planned group, skip multi-country groups, pick survivor with `pick_survivor`, merge losers via the merge tracker, save clean-partition cache entries for threads with no planned merges, finalize rescore/recompute once, commit. Remove per-group try/except and `_RunState`.

### 12. `RELATIONSHIP` rewrite

- Keep anchor loading, candidate recall, similarity/entity/actor thresholds, existing relationship pair-hash skip, decision-cache skip, `RELATIONSHIP_LLM_PAIRS_PER_RUN` cap, `SAME_INCIDENT` safety guards, and prompt unchanged.
- Use public `entities_compatible`/`soft_match_count`, shared relationship event views, pair hash, and adjudication runner.
- Two-phase apply: classify all allowed pairs before opening the write transaction. Then in one transaction iterate decisions in order: skip pairs whose endpoint already merged; for `SAME_INCIDENT`, enforce confidence and live safety guards, merge via the merge tracker using `pick_survivor`, record `SAME` cache entry; for rejected/unrelated outcomes record `DIFFERENT`; for persistable outcomes call `upsert_relationship` (existing relationship pair hash remains the skip key). Finalize merge effects and save cache entries in the same transaction, then commit.
- Remove private `_entities_compatible` import, `_pick_merge_survivor`, inline merge/rescore/recompute, per-batch commit, and swallowed persistence errors; a persistence failure now rolls back the run instead of losing cache entries.

### 13. Stage order stays fixed

Keeping the existing order avoids moving observable dependencies:

- `DESCRIBE` and `SCORE` run before `RECONCILE`/`THREAD` so events have descriptions, locations, importance scores, and selection tiers for merge adjudication, thread ranking/lead selection, and relationship `DROP` guards.
- `RECONCILE` runs before `THREAD` so duplicates are collapsed before thread assignment.
- `THREAD` runs before `CONSOLIDATE` because consolidation evaluates per-thread coverage.
- `RELATIONSHIP` runs last so it links final canonical events after merges; merge effects already rescore survivors and recompute threads during each merge stage.

### 14. Configuration and tunables

- Remove `EVENT_CLUSTER_WAVE_SIZE` from `config.py`, tests, and docs (agreed). Expected effect: no wave loop; one batch decision and persistence transaction per run; deployments still setting it have it ignored. Keep `EVENT_CLUSTER_WINDOW_DAYS`.
- Wire existing `EVENT_DESCRIBE_MAX_FAMILIES` (default `8`, validation `> 0` and `<= 8`) into describe's prompt slicing. Expected effect: default behavior unchanged; deployments that set a lower value now get shorter member-fact prompts (less context, slightly cheaper/faster describe calls).
- Change merge survivor policy as described in decision 5 (merge policy is a tunable in `hermes-db`). Expected effect: consistent survivor across merge paths; only equal-article-count merges can differ, with earlier report preferred over higher importance. Requires explicit approval before implementation.
- No other tunable, threshold, weight, prompt, or recall query changes. Stage constants remain module constants unless a later approved change moves them.

## Query budget

Cluster batch of 100 articles attaching to existing events and creating new clusters:

| Phase | Current | New |
| --- | --- | --- |
| Load articles | 1 | 1 |
| Candidate recall (pairs, event rows, signals) | 3 per wave, ~30 | 3 |
| New-cluster similarity | per non-auto article | 1 |
| Attach/create writes | ~5–8 per article | 0 |
| Aggregate refresh | ~3 per attach or create | 3 reads + 1 bulk update |
| Geocoding | inline per create/attach | 0 |
| Persistence | interleaved per wave | 1 events + 1 members + 1 articles + 1 finalize |
| **Approximate total** | **300–500** | **~15** |

Across the other stages, the same two-phase shape removes per-batch reloads and commits in `DESCRIBE`, per-pair commits in `RECONCILE`, three separate commit phases in `THREAD`, per-group commits in `CONSOLIDATE`, and per-batch commits in `RELATIONSHIP`. LLM/geocoding request counts stay the same.

## Risks / Trade-offs

- **Survivor policy change** (`RELATIONSHIP` tiebreak) → staging comparison should verify equal-count `SAME_INCIDENT` merges and canonical pin selection; revert to importance tiebreak only if the shared earlier-report rule causes a measurable quality regression.
- **Atomic rollback semantics** → one persistence error fails the bounded unit and rolls back its cache entries; retry reprocesses eligible rows and may re-spend LLM calls for that failed unit. Accepted for consistency and simpler failure handling.
- **Clustering quality drift** from dropping inline geocoded coordinates and using the seed article as provisional representative → run `build-events` against a staging snapshot before and after; compare event counts, membership groupings, duplicate rate, thread assignments, relationship counts, and map coverage; adjust only if drift is material.
- **Location coverage depends on describe** → verify events created by the new cluster path appear on the map after the same run. A location-less event with a set `member_hash` will not retry until membership changes; that is existing behavior and a separate follow-up.
- **Memory** from up to 40 candidates per article and bounded thread/event states → pop candidates per article as scored, keep batch and stage limits unchanged.
- **Unique current membership** → the planner assigns each article exactly once; assert uniqueness before persistence so `uq_event_members_current_article` cannot be violated.
- **Deferral latency** → budget-deferred cluster articles and thread events surface one run later; accepted to avoid duplicate pins and threads.
- **Describe family cap** → a lower `EVENT_DESCRIBE_MAX_FAMILIES` intentionally truncates prompt context; default 8 preserves current behavior.
- **LLM budget** → intra-batch adjudication still adds pairs to per-run caps; shared stats make deferred counts visible during staging validation.
- **Relationship rollback** → a persistence error now rolls back the whole relationship run instead of preserving earlier batches; retry reclassifies uncached pairs. Accepted for one-transaction consistency.

## Migration Plan

- No schema migration, no API/UI contract change, no dependency change.
- Deploy the worker only. Remove `EVENT_CLUSTER_WAVE_SIZE` from configuration and docs; deployments that still set it have it ignored. `EVENT_DESCRIBE_MAX_FAMILIES` now takes effect (default `8`).
- Staging validation (with user approval): run `build-events` on a database snapshot, then compare before/after event counts, current membership groupings, duplicate rate, thread assignments, relationship counts, map coverage, and survivor choices for equal-article-count merges.
- Rollback: revert the worker commit. Events, memberships, threads, relationships, and cache entries created by the new path are valid under the old code, so no data repair is required.
- Approval gates before implementation: confirm the survivor tiebreak change and the `EVENT_DESCRIBE_MAX_FAMILIES` wiring; `EVENT_CLUSTER_WAVE_SIZE` removal is already agreed.
