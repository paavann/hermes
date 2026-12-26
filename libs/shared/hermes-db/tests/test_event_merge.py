"""Tests for event merging and merge idempotency."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from conftest import make_async_session, make_uuid, run

from hermes_db.enums import (
    EventRelationshipType,
    EventScope,
    EventStatus,
    ImpactLevel,
    SelectionTier,
)
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_relationship import EventRelationship
from hermes_db.queries.events import MergeRedirect, merge


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _event(
    *,
    event_id: uuid.UUID,
    status: EventStatus = EventStatus.ACTIVE,
    merged_into_id: uuid.UUID | None = None,
    thread_id: uuid.UUID | None = None,
) -> MagicMock:
    event = MagicMock(spec=Event)
    event.id = event_id
    event.status = status
    event.merged_into_id = merged_into_id
    event.thread_id = thread_id
    event.member_hash = "old-hash"
    event.version = 3
    event.article_count = 2
    event.last_updated_at = NOW
    event.merged_at = None
    event.merge_reason = None
    return event


class TestResolveEventId:
    def test_returns_same_id_when_not_merged(self):
        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        event_id = make_uuid()

        assert run(merge.resolve_event_id(session, event_id)) == event_id
        session.scalar.assert_awaited_once()

    def test_follows_merge_redirect_chain(self):
        first_id = make_uuid()
        second_id = make_uuid()
        session = make_async_session()
        session.scalar = AsyncMock(side_effect=[second_id, None])

        assert run(merge.resolve_event_id(session, first_id)) == second_id

    def test_breaks_merge_cycles(self):
        first_id = make_uuid()
        second_id = make_uuid()
        session = make_async_session()
        session.scalar = AsyncMock(side_effect=[second_id, first_id])

        assert run(merge.resolve_event_id(session, first_id)) == first_id


class TestMerge:
    def test_rejects_self_merge(self):
        session = make_async_session()
        event_id = make_uuid()

        assert (
            run(merge.merge(session, survivor_id=event_id, loser_id=event_id, reason="dup"))
            is False
        )
        session.get.assert_not_awaited()

    def test_returns_false_when_events_missing(self):
        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        session.get = AsyncMock(return_value=None)

        assert (
            run(
                merge.merge(
                    session,
                    survivor_id=make_uuid(),
                    loser_id=make_uuid(),
                    reason="dup",
                )
            )
            is False
        )

    def test_returns_false_when_already_merged(self):
        survivor_id = make_uuid()
        loser_id = make_uuid()
        loser = _event(event_id=loser_id, merged_into_id=survivor_id)
        survivor = _event(event_id=survivor_id)

        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        session.get = AsyncMock(side_effect=[loser, survivor])

        assert (
            run(
                merge.merge(
                    session,
                    survivor_id=survivor_id,
                    loser_id=loser_id,
                    reason="dup",
                )
            )
            is False
        )
        session.execute.assert_not_awaited()
        session.flush.assert_not_awaited()

    def test_returns_false_when_loser_is_merged_status(self):
        loser = _event(event_id=make_uuid(), status=EventStatus.MERGED)
        survivor = _event(event_id=make_uuid())

        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        session.get = AsyncMock(side_effect=[loser, survivor])

        assert (
            run(
                merge.merge(
                    session,
                    survivor_id=survivor.id,
                    loser_id=loser.id,
                    reason="dup",
                )
            )
            is False
        )

    def test_merge_moves_members_and_redirects_loser(self):
        thread_id = make_uuid()
        loser = _event(event_id=make_uuid(), thread_id=thread_id)
        survivor = _event(event_id=make_uuid())

        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        session.get = AsyncMock(side_effect=[loser, survivor])

        aggregate = MagicMock()
        aggregate.latest_published_at = NOW

        with patch(
            "hermes_db.queries.events.merge.recompute",
            new_callable=AsyncMock,
            return_value=aggregate,
        ) as recompute_mock:
            merged = run(
                merge.merge(
                    session,
                    survivor_id=survivor.id,
                    loser_id=loser.id,
                    reason="same incident",
                    now=NOW,
                )
            )

        assert merged is True
        assert session.execute.await_count == 5
        assert recompute_mock.await_args_list[0].args == (session, loser.id)
        assert recompute_mock.await_args_list[1].args == (session, survivor.id)
        session.flush.assert_awaited_once()

        assert loser.status == EventStatus.MERGED
        assert loser.merged_into_id == survivor.id
        assert loser.merged_at == NOW
        assert loser.merge_reason == "same incident"
        assert loser.thread_id is None
        assert loser.version == 4

        assert survivor.thread_id == thread_id
        assert survivor.member_hash is None
        assert survivor.latest_published_at == NOW
        assert survivor.version == 4
        assert survivor.last_updated_at == NOW

    def test_repeated_merge_is_idempotent(self):
        survivor_id = make_uuid()
        loser_id = make_uuid()
        loser = _event(event_id=loser_id)
        survivor = _event(event_id=survivor_id)

        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        session.get = AsyncMock(side_effect=[loser, survivor, loser, survivor])

        aggregate = MagicMock()
        aggregate.latest_published_at = NOW

        with patch(
            "hermes_db.queries.events.merge.recompute",
            new_callable=AsyncMock,
            return_value=aggregate,
        ):
            assert (
                run(
                    merge.merge(
                        session,
                        survivor_id=survivor_id,
                        loser_id=loser_id,
                        reason="dup",
                        now=NOW,
                    )
                )
                is True
            )
            assert (
                run(
                    merge.merge(
                        session,
                        survivor_id=survivor_id,
                        loser_id=loser_id,
                        reason="dup",
                        now=NOW,
                    )
                )
                is False
            )

        assert loser.merged_into_id == survivor_id

    def test_repoints_unique_edges_and_deletes_conflicting_edges(self):
        survivor = _event(event_id=make_uuid())
        loser = _event(event_id=make_uuid())
        third_unique = make_uuid()
        third_shared = make_uuid()

        survivor_to_shared = EventRelationship(
            id=make_uuid(),
            source_event_id=survivor.id,
            target_event_id=third_shared,
            relationship_type=EventRelationshipType.RELATED,
            confidence=0.9,
            rationale="Existing link",
            pair_hash="h1",
        )
        loser_to_unique = EventRelationship(
            id=make_uuid(),
            source_event_id=loser.id,
            target_event_id=third_unique,
            relationship_type=EventRelationshipType.REACTION,
            confidence=0.85,
            rationale="Watch party",
            pair_hash="h2",
        )
        loser_to_shared = EventRelationship(
            id=make_uuid(),
            source_event_id=third_shared,
            target_event_id=loser.id,
            relationship_type=EventRelationshipType.CAUSED,
            confidence=0.75,
            rationale="Duplicate third-party link",
            pair_hash="h3",
        )

        empty_result = MagicMock()
        select_result = MagicMock()
        select_scalars = MagicMock()
        select_scalars.all.return_value = [
            survivor_to_shared,
            loser_to_unique,
            loser_to_shared,
        ]
        select_result.scalars.return_value = select_scalars

        session = make_async_session()
        session.scalar = AsyncMock(return_value=None)
        session.get = AsyncMock(side_effect=[loser, survivor])
        session.execute = AsyncMock(
            side_effect=[
                empty_result,
                empty_result,
                empty_result,
                empty_result,
                select_result,
                empty_result,
            ]
        )

        aggregate = MagicMock()
        aggregate.latest_published_at = NOW
        with patch(
            "hermes_db.queries.events.merge.recompute",
            new_callable=AsyncMock,
            return_value=aggregate,
        ):
            merged = run(
                merge.merge(
                    session,
                    survivor_id=survivor.id,
                    loser_id=loser.id,
                    reason="dup",
                    now=NOW,
                )
            )

        assert merged is True
        assert loser_to_unique.source_event_id == survivor.id
        assert session.execute.await_count == 6
        delete_stmt = session.execute.call_args_list[-1].args[0]
        assert loser_to_shared.id in delete_stmt.compile().params["id_1"]


class TestRecentStates:
    def test_hydrates_actors_on_event_pair_state(self):
        event_id = make_uuid()
        row = MagicMock()
        row.id = event_id
        row.ai_headline = "Israeli attacks on Gaza"
        row.ai_summary = "Summary"
        row.category = "CONFLICT"
        row.event_time = NOW
        row.latest_published_at = NOW
        row.first_reported_at = NOW
        row.country_code = "PS"
        row.location_name = "Gaza Strip"
        row.latitude = 31.54
        row.longitude = 34.46
        row.embedding_model = "embed-1"
        row.member_hash = "mh"
        row.article_count = 1
        row.thread_id = None
        row.status = EventStatus.ACTIVE
        row.scope = EventScope.CITY
        row.impact_level = ImpactLevel.MAJOR
        row.selection_tier = SelectionTier.PRIMARY
        row.actors = [{"name": "Israel", "kind": "STATE", "role": "ACTOR", "country_code": "IL"}]

        session = make_async_session(execute_all=[row])
        states = run(merge.recent_states(session, since=NOW, limit=10))

        assert len(states) == 1
        assert states[0].impact_level == ImpactLevel.MAJOR
        assert states[0].selection_tier == SelectionTier.PRIMARY
        assert states[0].actors == (
            {"name": "Israel", "kind": "STATE", "role": "ACTOR", "country_code": "IL"},
        )
        sql = str(session.execute.call_args.args[0].compile())
        assert "embedding " not in sql.split("FROM")[0]

    def test_candidate_entities_uses_lateral_label_entities(self):
        ev_id = make_uuid()
        row = MagicMock()
        row.event_id = ev_id
        row.entities = [{"name": " Kyiv "}, {"name": "SUPARCO"}]
        session = make_async_session(execute_all=[row])

        entities = run(merge.candidate_entities(session, [ev_id]))

        assert entities == {ev_id: {"kyiv", "suparco"}}
        sql = str(session.execute.call_args.args[0].compile())
        assert "JOIN LATERAL" in sql
        assert "article_labels" in sql


class TestMemberPairInputsAndApplyMerges:
    def test_member_pair_inputs_loads_families_and_entities_in_one_query(self):
        assert run(merge.member_pair_inputs(make_async_session(), ())) == ({}, {})

        ev_id = make_uuid()
        fam_id = make_uuid()
        row_one = MagicMock(
            event_id=ev_id,
            family_id=fam_id,
            entities=[{"name": " Kyiv "}, {"name": "SUPARCO"}],
        )
        row_two = MagicMock(
            event_id=ev_id,
            family_id=None,
            entities=None,
        )
        session = make_async_session(execute_all=[row_one, row_two])

        families, entities = run(merge.member_pair_inputs(session, [ev_id]))

        assert families == {ev_id: frozenset({fam_id})}
        assert entities == {ev_id: {"kyiv", "suparco"}}
        assert session.execute.await_count == 1

    def test_apply_merges_returns_empty_when_no_unmerged_losers(self):
        session = make_async_session(execute_scalars=[])
        result = run(
            merge.apply_merges(
                session,
                [MergeRedirect(loser_id=make_uuid(), survivor_id=make_uuid(), reason="auto")],
                now=NOW,
            )
        )
        assert result == {}
        assert session.execute.await_count == 1

    def test_apply_merges_executes_bulk_updates_and_dedups_relationships(self):
        from sqlalchemy.dialects import postgresql

        survivor_id = make_uuid()
        loser_a = make_uuid()
        loser_b = make_uuid()
        other_unique = make_uuid()
        other_shared = make_uuid()

        rel_direct = EventRelationship(
            id=make_uuid(),
            source_event_id=loser_a,
            target_event_id=survivor_id,
            relationship_type=EventRelationshipType.RELATED,
            confidence=0.9,
            rationale="Direct",
            pair_hash="d",
        )
        rel_survivor_shared = EventRelationship(
            id=make_uuid(),
            source_event_id=survivor_id,
            target_event_id=other_shared,
            relationship_type=EventRelationshipType.RELATED,
            confidence=0.9,
            rationale="Survivor link",
            pair_hash="s",
        )
        rel_loser_shared = EventRelationship(
            id=make_uuid(),
            source_event_id=other_shared,
            target_event_id=loser_b,
            relationship_type=EventRelationshipType.CAUSED,
            confidence=0.8,
            rationale="Colliding loser link",
            pair_hash="c",
        )
        rel_loser_unique = EventRelationship(
            id=make_uuid(),
            source_event_id=loser_b,
            target_event_id=other_unique,
            relationship_type=EventRelationshipType.REACTION,
            confidence=0.85,
            rationale="Repointed link",
            pair_hash="u",
        )

        retired_result = MagicMock()
        retired_result.scalars.return_value.all.return_value = [loser_a, loser_b]
        empty_result = MagicMock()
        rel_select_result = MagicMock()
        rel_select_result.scalars.return_value.all.return_value = [
            rel_direct,
            rel_survivor_shared,
            rel_loser_shared,
            rel_loser_unique,
        ]

        session = make_async_session()
        session.execute = AsyncMock(
            side_effect=[
                retired_result,     # 1. UPDATE events losers RETURNING
                empty_result,       # 2. UPDATE event_members
                empty_result,       # 3. UPDATE articles
                empty_result,       # 4. UPDATE event_tls
                rel_select_result,  # 5. SELECT event_relationships
                empty_result,       # 6. DELETE conflicting/self-loop relationships
                empty_result,       # 7. UPDATE repointed relationships
                empty_result,       # 8. UPDATE events survivors
            ]
        )

        aggregates = {survivor_id: MagicMock(latest_published_at=NOW)}
        thread_id = make_uuid()
        with patch(
            "hermes_db.queries.events.merge.recompute_many",
            new_callable=AsyncMock,
            return_value=aggregates,
        ) as recompute_mock:
            result = run(
                merge.apply_merges(
                    session,
                    [
                        MergeRedirect(loser_id=loser_a, survivor_id=survivor_id, reason="auto"),
                        MergeRedirect(loser_id=loser_b, survivor_id=loser_a, reason="llm:same"),
                    ],
                    inherited_threads={survivor_id: thread_id},
                    now=NOW,
                )
            )

        assert result == aggregates
        recompute_mock.assert_awaited_once_with(session, [survivor_id], now=NOW)
        assert session.execute.await_count == 8

        delete_stmt = session.execute.call_args_list[5].args[0]
        deleted_ids = set(delete_stmt.compile(dialect=postgresql.dialect()).params["id_1"])
        assert deleted_ids == {rel_direct.id, rel_loser_shared.id}

        repoint_sql = str(
            session.execute.call_args_list[6].args[0].compile(dialect=postgresql.dialect())
        )
        assert "repoint_relationships" in repoint_sql
        survivor_sql = str(
            session.execute.call_args_list[7].args[0].compile(dialect=postgresql.dialect())
        )
        assert "merge_survivors" in survivor_sql
