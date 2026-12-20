# Spec Delta

## Purpose

Assigns each newly labeled article to a single event pin, either by attaching it to an existing event or by forming a new cluster, while keeping membership decisions bounded, deterministic, and separate from description and geocoding.

## ADDED Requirements

### Requirement: Window-scoped bounded clustering
The cluster stage SHALL process only labeled, non-rejected articles with no event assignment whose effective time falls within the configured lookback window, and SHALL process at most the configured batch size per run.

#### Scenario: Unmapped in-window article is clustered
- **WHEN** an article is labeled, has no event assignment, and its effective time is inside the lookback window
- **THEN** the article is assigned to an event during the run

#### Scenario: Old news is not clustered
- **WHEN** an unmapped labeled article's effective time is older than the lookback window
- **THEN** the article remains unmapped and is not attached to any current event

#### Scenario: Batch size bounds the run
- **WHEN** more unmapped in-window articles exist than the configured batch size
- **THEN** at most the batch size is processed in the run and the remainder stays eligible for a later run

### Requirement: Single assignment per article
Each processed article SHALL be assigned to exactly one event, either an existing event or a newly created one, or be deferred; no article SHALL receive more than one current membership.

#### Scenario: Article matches an existing event
- **WHEN** an article's best candidate event passes automatic attachment or is adjudicated the same
- **THEN** the article is attached to that event and not to any other candidate

#### Scenario: Article matches no event
- **WHEN** an article has no candidate event at or above the gray-band threshold
- **THEN** the article becomes the seed member of a newly created event

#### Scenario: Multiple qualifying candidates
- **WHEN** an article qualifies for more than one existing event
- **THEN** exactly one event is chosen, preferring the highest-scoring same-event candidate

### Requirement: Pairwise scoring and gray-band adjudication
Article-to-event matching SHALL combine embedding similarity, entity overlap, location compatibility, time proximity, action overlap, and event-form compatibility; pairs scoring at least 0.80 SHALL attach automatically, pairs scoring 0.60 to 0.80 SHALL be adjudicated by the LLM, and vetoed pairs SHALL never attach.

#### Scenario: Automatic attachment
- **WHEN** the best candidate pair scores at least 0.80 and is not vetoed
- **THEN** the article is attached without an LLM call

#### Scenario: Gray-band pair adjudicated the same
- **WHEN** the best candidate pair scores between 0.60 and 0.80 and adjudication returns SAME
- **THEN** the article is attached to that event

#### Scenario: Gray-band pair adjudicated different
- **WHEN** the best candidate pair scores between 0.60 and 0.80 and adjudication returns DIFFERENT
- **THEN** the article is not attached to that event

#### Scenario: Vetoed pair never attaches
- **WHEN** a candidate pair is vetoed on time, location, or disjoint entities
- **THEN** the article is never attached to that event regardless of its score

### Requirement: Same-run cluster formation
Articles that match no existing event SHALL be matched against new clusters formed earlier in the same run before each unmatched article creates its own event, using the same scoring thresholds and gray-band adjudication as existing-event matching.

#### Scenario: Later article joins a same-run cluster
- **WHEN** two unmatched articles in the same run describe the same occurrence and score at or above the automatic threshold
- **THEN** the later article joins the earlier article's cluster and one event is created for both

#### Scenario: Same-run gray pair joins after adjudication
- **WHEN** an unmatched article scores in the gray band against a same-run cluster and adjudication returns SAME
- **THEN** the article joins that cluster instead of creating a second event

#### Scenario: Same-run gray pair stays separate
- **WHEN** an unmatched article scores in the gray band against a same-run cluster and adjudication returns DIFFERENT
- **THEN** the article forms its own cluster

### Requirement: Budget exhaustion defers gray-band articles
When the per-stage adjudication limit or per-run LLM budget prevents adjudication, gray-band articles SHALL remain unmapped and eligible for a later run instead of creating duplicate events. This applies to existing-event and same-run gray pairs. When adjudication is attempted but returns no decision, the article SHALL proceed as a separate cluster.

#### Scenario: Existing-event budget exhaustion defers instead of duplicating
- **WHEN** a gray-band article cannot be adjudicated against an existing event because the pair limit or LLM call budget is spent
- **THEN** the article remains labeled and unmapped for a later run and no new event is created for it

#### Scenario: Same-run budget exhaustion defers instead of duplicating
- **WHEN** a leftover article scores in the gray band against a same-run cluster but cannot be adjudicated because the pair limit or LLM call budget is spent
- **THEN** the article remains labeled and unmapped for a later run and no new event is created for it

#### Scenario: Deferred article is retried on a later run
- **WHEN** a later run has adjudication budget available
- **THEN** the deferred article is reconsidered and assigned or deferred again

#### Scenario: Adjudication failure falls back to a new cluster
- **WHEN** adjudication is called for a gray-band article but returns no decision
- **THEN** the article proceeds as a separate cluster rather than being deferred

### Requirement: Cluster owns membership only
The cluster stage SHALL determine membership and the minimum event fields needed for candidate recall; it SHALL NOT synthesize event descriptions or resolve coordinates. Any event whose membership changed SHALL be marked so the describe stage regenerates its text, locations, and coordinates.

#### Scenario: New event awaits description and coordinates
- **WHEN** clustering creates a new event
- **THEN** the event has member-derived locations and is marked for description without coordinates resolved during clustering

#### Scenario: Membership change invalidates the description
- **WHEN** an article is attached to an existing event
- **THEN** the event is marked so the describe stage regenerates its description and coordinates

#### Scenario: Clustering performs no geocoding
- **WHEN** clustering runs
- **THEN** it makes no geocoding requests and leaves coordinate resolution to the describe stage

### Requirement: Atomic bulk persistence
All membership changes from a run SHALL be persisted atomically: either every assignment in the batch is committed or none is. A failed run SHALL NOT leave articles partially assigned, and retrying after a failure SHALL NOT create duplicate events or duplicate current memberships.

#### Scenario: Persistence failure leaves no partial assignment
- **WHEN** persisting a batch fails partway through
- **THEN** no article or event membership from that batch is committed

#### Scenario: Retry after failure is safe
- **WHEN** the stage runs again after a failed persistence
- **THEN** the same articles are processed and each receives exactly one assignment without duplicate events

#### Scenario: Bulk writes do not scale per article
- **WHEN** a batch attaches many articles to many events
- **THEN** event creation, membership assignment, and aggregate refresh are issued as bulk operations rather than one statement per article
