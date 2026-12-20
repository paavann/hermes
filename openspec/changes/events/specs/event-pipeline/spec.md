# Spec Delta

## Purpose

Defines the shared execution contract for the `build-events` pipeline: how stages separate decisions from persistence, defer budget-limited work, share adjudication caching, and assign ownership of descriptions, coordinates, and merge effects.

## ADDED Requirements

### Requirement: Two-phase stage execution with atomic application
Every build-events stage SHALL complete reads, scoring, LLM adjudication, and geocoding before opening its write transaction. All domain writes and decision-cache entries for one bounded unit of work (cluster batch, describe round, score page, reconcile run, thread run, consolidate run, relationship run) SHALL commit in one transaction; a persistence failure SHALL roll back that unit and fail the stage.

#### Scenario: External calls happen outside the write transaction
- **WHEN** a stage calls an LLM or the geocoding service
- **THEN** no database write transaction is open, and the results are applied afterward

#### Scenario: Persistence failure rolls back the bounded unit
- **WHEN** persisting a bounded unit fails partway through
- **THEN** no domain rows or decision-cache entries from that unit are committed and the stage fails

#### Scenario: Retry after failure is safe
- **WHEN** a stage runs again after a rolled-back unit
- **THEN** the same eligible items are processed without creating duplicate events, memberships, merges, threads, or relationships

#### Scenario: Describe rounds commit independently
- **WHEN** a describe run processes a backlog in multiple rounds and a later round fails
- **THEN** earlier committed rounds remain committed and the failing round leaves no partial updates

### Requirement: Budget deferral without fallback artifacts
When a per-stage adjudication limit or the per-run LLM call budget prevents a needed adjudication, the affected item SHALL remain eligible for a later run and SHALL NOT create a fallback artifact: a cluster article stays unmapped, a thread event stays unthreaded, and merge or relationship pairs stay separate. When an LLM call is attempted but returns no decision, the stage SHALL fail open without caching a verdict.

#### Scenario: Cluster defers instead of creating a duplicate
- **WHEN** a gray-band cluster article cannot be adjudicated because the pair limit or LLM budget is spent
- **THEN** the article remains labeled and unmapped for the next run

#### Scenario: Thread defers instead of creating a duplicate thread
- **WHEN** a gray-band thread event cannot be adjudicated because the pair limit or LLM budget is spent
- **THEN** the event remains unthreaded for the next run and is not grouped into a newly created thread

#### Scenario: Reconciliation leaves undecided pairs separate
- **WHEN** a gray-band event pair cannot be adjudicated because the pair limit or LLM budget is spent
- **THEN** the events remain separate and the pair is eligible for reconsideration on a later run

#### Scenario: Consolidation stops and defers remaining threads
- **WHEN** the consolidation thread limit or LLM budget is spent before all candidate threads are evaluated
- **THEN** decisions already made are applied and the remaining threads are deferred to a later run

#### Scenario: Relationship applies completed decisions and defers the rest
- **WHEN** the relationship LLM budget is exhausted after some batches are classified
- **THEN** the decisions already made are applied and committed, and the remaining pairs are deferred to a later run

#### Scenario: Attempted adjudication failure fails open
- **WHEN** an LLM adjudication call is attempted but returns no decision
- **THEN** no verdict is cached, cluster forms a separate cluster, thread may form a new thread, and merge or relationship stages leave the events separate

### Requirement: Shared versioned adjudication cache
Adjudication SHALL compute stable SHA-256 decision keys per domain from canonical identifiers, current member-state versions, and prompt version. Identical state and prompt version SHALL reuse cached decisions without an LLM call; a prompt version change SHALL invalidate old entries; newly decided cache entries SHALL be persisted in the same transaction as the applied outcome.

#### Scenario: Cached decision avoids an LLM call
- **WHEN** a pair or thread hash matches a cached decision for the same prompt version
- **THEN** the cached decision is used and no LLM call is spent

#### Scenario: Prompt version change re-evaluates
- **WHEN** the prompt version changes
- **THEN** the computed decision key differs and the item is re-evaluated rather than reusing the old verdict

#### Scenario: Cache and outcome commit atomically
- **WHEN** applying a decision and saving its cache entry fails during persistence
- **THEN** both the domain write and the cache entry are rolled back together

#### Scenario: Decision domains remain isolated
- **WHEN** different stages evaluate pairs with overlapping event or article identifiers
- **THEN** their domain-scoped decision keys do not collide in the shared decision cache

### Requirement: Describe owns synthesized text and coordinates
The describe stage SHALL be the sole owner of synthesized event text, event locations, and resolved event and actor coordinates. It SHALL honor `EVENT_DESCRIBE_MAX_FAMILIES` for member facts per prompt, use member-derived fallback text when synthesis returns no description, set `member_hash`, and increment event version once per described event.

#### Scenario: Configured family cap limits prompt facts
- **WHEN** `EVENT_DESCRIBE_MAX_FAMILIES` is lower than the number of independent family facts for an event
- **THEN** the prompt includes at most that many family facts while the event's member hash still reflects its current family-representative members

#### Scenario: Failed synthesis uses member fallback
- **WHEN** the LLM returns no description for an event
- **THEN** the event receives fallback headline and summary from member facts, its description key is set, and its version is incremented

#### Scenario: Coordinates resolve only through the shared geocoder
- **WHEN** an event or its actors need coordinates
- **THEN** coordinates are resolved through the configured geocoding service outside the write transaction and LLM-supplied coordinates are never accepted

#### Scenario: Membership change triggers regeneration
- **WHEN** clustering or a merge changes an event's membership
- **THEN** the event's description key is cleared so the describe stage regenerates its text, locations, and coordinates

### Requirement: Stable pipeline stage order
The build-events pipeline SHALL execute stages in the order `CLUSTER`, `DESCRIBE`, `SCORE`, `RECONCILE`, `THREAD`, `CONSOLIDATE`, `RELATIONSHIP`, so new events are described and scored before reconciliation, threads are assigned before consolidation, and relationships are discovered on final canonical events.

#### Scenario: New events are described and scored before reconciliation
- **WHEN** clustering creates or updates events in a run
- **THEN** describe and score process them before reconcile evaluates duplicate pairs

#### Scenario: Threads exist before consolidation
- **WHEN** consolidation evaluates same-occurrence coverage
- **THEN** thread assignment has already run in the same build-events run

#### Scenario: Relationships evaluate post-merge events
- **WHEN** reconciliation or consolidation merges duplicate events
- **THEN** relationship discovery runs afterward on the surviving canonical events
