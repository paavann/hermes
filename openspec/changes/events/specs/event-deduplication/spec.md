# Spec Delta

## ADDED Requirements

### Requirement: Deterministic survivor selection and unified merge application
All merge paths (reconciliation, consolidation, and relationship `SAME_INCIDENT` handoff) SHALL select the survivor by highest current article count, then earliest `first_reported_at`, then lowest UUID. Every merge SHALL use one application path that merges the loser, rescores the survivor once, and recomputes each affected thread once; all decided merges from a run SHALL commit atomically after adjudication.

#### Scenario: Equal article counts keep the earlier report
- **WHEN** two duplicate events have the same current article count but different `first_reported_at` values
- **THEN** the event with the earlier `first_reported_at` survives the merge

#### Scenario: Identical counts and timestamps use a deterministic tiebreak
- **WHEN** two duplicate events have equal article counts and equal `first_reported_at` values
- **THEN** the event with the lower UUID survives regardless of pair order

#### Scenario: Relationship handoff uses the canonical survivor policy
- **WHEN** relationship classification marks two equal-article-count events as `SAME_INCIDENT` and the events differ in `first_reported_at` or importance
- **THEN** the earlier-reported event survives according to the shared policy rather than preferring higher importance

#### Scenario: Multiple losers rescore and recompute once
- **WHEN** one survivor absorbs several duplicate events in a run
- **THEN** the survivor is rescored once after all merges and each affected thread is recomputed once

#### Scenario: Failed merge persistence rolls back the run's merges
- **WHEN** persisting one merge fails during the apply transaction
- **THEN** no merge from that run is committed and the stage fails
