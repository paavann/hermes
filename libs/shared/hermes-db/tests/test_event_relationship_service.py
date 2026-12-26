"""Tests for hermes_db.queries.events.relationships."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import make_async_session, make_uuid, run
from sqlalchemy.dialects import postgresql

from hermes_db.enums import EventRelationshipType
from hermes_db.models.events.event_relationship import EventRelationship
from hermes_db.queries.events import relationships
from hermes_db.queries.events.relationships import (
    RelationshipAnchorEvent,
    canonical_pair_key,
)


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _exec_result(rows: list[object]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


def _anchor(
    *,
    event_id: uuid.UUID | None = None,
    embedding_model: str | None = "test-embed",
) -> RelationshipAnchorEvent:
    return RelationshipAnchorEvent(
        id=event_id or make_uuid(),
        ai_headline="Headline",
        ai_summary="Summary",
        category="TECHNOLOGY",
        country_code="CN",
        location_name="Beijing, China",
        event_time=NOW,
        latest_published_at=NOW,
        first_reported_at=NOW,
        member_hash="mhash",
        version=1,
        embedding_model=embedding_model,
        entities=frozenset({"tiangong"}),
    )


def _event_row(
    *,
    event_id: uuid.UUID,
    headline: str = "Headline",
    actors: list[dict[str, object]] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=event_id,
        ai_headline=headline,
        ai_summary="Summary",
        category="SCIENCE",
        country_code="PK",
        location_name="Islamabad, Pakistan",
        event_time=NOW,
        latest_published_at=NOW,
        first_reported_at=NOW,
        member_hash="mhash",
        version=2,
        embedding_model="test-embed",
        actors=actors,
    )


class TestCanonicalPairKey:
    def test_orders_uuids_deterministically(self):
        left = uuid.UUID("00000000-0000-0000-0000-000000000001")
        right = uuid.UUID("00000000-0000-0000-0000-000000000002")
        assert canonical_pair_key(right, left) == (left, right)
        assert canonical_pair_key(left, right) == (left, right)


class TestRecallAndAnchors:
    def test_recent_anchor_events_hydrates_entities_without_heavy_columns(self):
        event_id = make_uuid()
        row = _event_row(
            event_id=event_id,
            actors=[
                {
                    "name": "  Israel ",
                    "kind": "STATE",
                    "role": "ACTOR",
                    "location_name": "Israel",
                    "country_code": "IL",
                }
            ],
        )
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _exec_result([row]),
                _exec_result(
                    [
                        SimpleNamespace(
                            event_id=event_id,
                            entities=[{"name": " Zeeshan   Ali "}, {"name": "SUPARCO"}],
                        )
                    ]
                ),
            ]
        )

        anchors = run(
            relationships.recent_anchor_events(session, since=NOW, limit=10)
        )

        assert len(anchors) == 1
        assert anchors[0].id == event_id
        assert anchors[0].entities == frozenset({"zeeshan ali", "suparco"})
        assert anchors[0].actor_keys == frozenset({"israel"})
        assert anchors[0].actors[0]["country_code"] == "IL"

        anchor_sql = str(
            session.execute.call_args_list[0]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        select_clause = anchor_sql.split("FROM")[0]
        assert "embedding " not in select_clause
        assert "importance_score" not in select_clause
        assert "ST_X" not in select_clause

        entities_sql = str(
            session.execute.call_args_list[1]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "JOIN LATERAL" in entities_sql
        assert "article_labels" in entities_sql

    def test_batch_neighbor_candidates_skips_when_no_embedding_model(self):
        session = make_async_session()
        anchor = _anchor(embedding_model=None)

        assert run(
            relationships.batch_neighbor_candidates(session, [], since=NOW)
        ) == ([], {})
        assert run(
            relationships.batch_neighbor_candidates(session, [anchor], since=NOW)
        ) == ([], {})
        session.execute.assert_not_awaited()

    def test_batch_neighbor_candidates_uses_lateral_and_hydrates_only_missing(self):
        a1 = _anchor()
        a2 = _anchor()
        extra_id = make_uuid()
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(
                    [
                        SimpleNamespace(
                            anchor_id=a1.id, neighbor_id=a2.id, similarity=0.88
                        ),
                        SimpleNamespace(
                            anchor_id=a1.id, neighbor_id=extra_id, similarity=0.75
                        ),
                    ]
                ),
                _exec_result([_event_row(event_id=extra_id)]),
                _exec_result(
                    [
                        SimpleNamespace(
                            event_id=extra_id, entities=[{"name": "SpaceX"}]
                        )
                    ]
                ),
            ]
        )

        pairs, extra_by_id = run(
            relationships.batch_neighbor_candidates(
                session,
                [a1, a2],
                since=NOW,
                min_embedding_sim=0.62,
                limit_per_event=8,
            )
        )

        assert pairs == [(a1.id, a2.id, 0.88), (a1.id, extra_id, 0.75)]
        assert set(extra_by_id) == {extra_id}
        assert extra_by_id[extra_id].entities == frozenset({"spacex"})

        lateral_sql = str(
            session.execute.call_args_list[0]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "JOIN LATERAL" in lateral_sql
        assert "country_code" not in lateral_sql
        select_clause = lateral_sql.split("FROM")[0]
        assert "ai_headline" not in select_clause

    def test_pair_cosine_similarities_computes_in_sql(self):
        empty_session = make_async_session()
        assert (
            run(relationships.pair_cosine_similarities(empty_session, [])) == {}
        )
        empty_session.execute.assert_not_awaited()

        k1 = (make_uuid(), make_uuid())
        k2 = (make_uuid(), make_uuid())
        session = make_async_session(
            execute_all=[
                SimpleNamespace(left_id=k1[0], right_id=k1[1], similarity=0.74),
                SimpleNamespace(left_id=k2[0], right_id=k2[1], similarity=None),
            ]
        )
        sims = run(relationships.pair_cosine_similarities(session, [k1, k2, k1]))
        assert sims == {k1: 0.74}
        sql = str(
            session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
        )
        assert "VALUES" in sql
        assert "cosine_distance" in sql or "<=>" in sql


class TestUpsertAndRead:
    def test_upsert_rejects_self_loop(self):
        session = make_async_session()
        event_id = make_uuid()

        with pytest.raises(ValueError, match="distinct"):
            run(
                relationships.upsert_relationship(
                    session,
                    source_event_id=event_id,
                    target_event_id=event_id,
                    relationship_type=EventRelationshipType.RELATED,
                    confidence=0.8,
                    rationale="Same event.",
                    pair_hash="hash",
                )
            )

    def test_upsert_inserts_new_relationship(self):
        session = make_async_session(execute_scalar_one_or_none=None)
        src = make_uuid()
        tgt = make_uuid()

        rel = run(
            relationships.upsert_relationship(
                session,
                source_event_id=src,
                target_event_id=tgt,
                relationship_type=EventRelationshipType.REACTION,
                confidence=0.91,
                rationale="   Students gathered at SUPARCO to watch Zeeshan Ali.  ",
                pair_hash="hash-1",
            )
        )

        assert isinstance(rel, EventRelationship)
        assert rel.source_event_id == src
        assert rel.target_event_id == tgt
        assert rel.relationship_type == EventRelationshipType.REACTION
        assert rel.rationale == "Students gathered at SUPARCO to watch Zeeshan Ali."
        session.add.assert_called_once_with(rel)
        session.flush.assert_awaited_once()

    def test_upsert_updates_existing_even_when_direction_reverses(self):
        src = make_uuid()
        tgt = make_uuid()
        existing = EventRelationship(
            source_event_id=tgt,
            target_event_id=src,
            relationship_type=EventRelationshipType.RELATED,
            confidence=0.72,
            rationale="Initial link.",
            pair_hash="old-hash",
        )
        session = make_async_session(execute_scalar_one_or_none=existing)

        rel = run(
            relationships.upsert_relationship(
                session,
                source_event_id=src,
                target_event_id=tgt,
                relationship_type=EventRelationshipType.CAUSED,
                confidence=0.88,
                rationale="Planes triggered alert.",
                pair_hash="new-hash",
            )
        )

        assert rel is existing
        assert existing.source_event_id == src
        assert existing.target_event_id == tgt
        assert existing.relationship_type == EventRelationshipType.CAUSED
        assert existing.confidence == 0.88
        assert existing.pair_hash == "new-hash"
        session.add.assert_not_called()
        session.flush.assert_awaited_once()

    def test_existing_pair_hashes_maps_canonical_keys(self):
        a = make_uuid()
        b = make_uuid()
        session = make_async_session(execute_all=[(b, a, "hash-ab")])

        result = run(relationships.existing_pair_hashes(session, [(a, b)]))

        assert result == {canonical_pair_key(a, b): "hash-ab"}

    def test_relationships_for_event_projects_direction(self):
        center = make_uuid()
        out_target = make_uuid()
        in_source = make_uuid()
        row_out = SimpleNamespace(
            id=make_uuid(),
            source_event_id=center,
            target_event_id=out_target,
            relationship_type=EventRelationshipType.REACTION.value,
            confidence=0.9,
            rationale="Watch party reacted to launch.",
            src_headline="Watch party",
            src_category="TECHNOLOGY",
            src_color="#00f0ff",
            src_location="Islamabad, Pakistan",
            src_lat=33.69,
            src_lng=73.06,
            src_score=28.0,
            src_time=NOW,
            tgt_headline="Boards Tiangong",
            tgt_category="SCIENCE",
            tgt_color="#a855f7",
            tgt_location="Beijing, China",
            tgt_lat=39.9,
            tgt_lng=116.4,
            tgt_score=40.0,
            tgt_time=NOW,
        )
        row_in = SimpleNamespace(
            id=make_uuid(),
            source_event_id=in_source,
            target_event_id=center,
            relationship_type=EventRelationshipType.CAUSED.value,
            confidence=0.85,
            rationale="Earlier briefing led to watch party.",
            src_headline="Briefing",
            src_category="SCIENCE",
            src_color="#a855f7",
            src_location="Beijing, China",
            src_lat=39.9,
            src_lng=116.4,
            src_score=32.0,
            src_time=NOW,
            tgt_headline="Watch party",
            tgt_category="TECHNOLOGY",
            tgt_color="#00f0ff",
            tgt_location="Islamabad, Pakistan",
            tgt_lat=33.69,
            tgt_lng=73.06,
            tgt_score=28.0,
            tgt_time=NOW,
        )
        session = make_async_session(execute_all=[row_out, row_in])

        views = run(relationships.relationships_for_event(session, center))

        assert len(views) == 2
        assert views[0].direction == "OUTGOING"
        assert views[0].related_event_id == out_target
        assert views[0].related_latitude == 39.9
        assert views[1].direction == "INCOMING"
        assert views[1].related_event_id == in_source

    def test_relationships_for_event_ids_returns_map_edges(self):
        src = make_uuid()
        tgt = make_uuid()
        edge_id = make_uuid()
        row = SimpleNamespace(
            id=edge_id,
            source_event_id=src,
            target_event_id=tgt,
            relationship_type=EventRelationshipType.FOLLOW_UP.value,
            confidence=0.89,
            rationale="Embassy threat escalated into closure order.",
            src_headline="Threatens closure",
            src_category="POLITICS",
            src_color="#3b82f6",
            src_location="Pyongyang",
            src_country="KP",
            src_lat=39.03,
            src_lng=125.76,
            tgt_headline="Orders closure",
            tgt_category="CONFLICT",
            tgt_color="#ef4444",
            tgt_location="Pyongyang",
            tgt_country="KP",
            tgt_lat=39.03,
            tgt_lng=125.76,
        )
        session = make_async_session(execute_all=[row])

        edges = run(relationships.relationships_for_event_ids(session, [src]))

        assert len(edges) == 1
        assert edges[0].id == edge_id
        assert edges[0].relationship_type == EventRelationshipType.FOLLOW_UP
        assert edges[0].source_country_code == "KP"
        assert edges[0].target_country_code == "KP"
        assert edges[0].source_latitude == 39.03

    def test_counts_for_events_aggregates_both_directions(self):
        a = make_uuid()
        b = make_uuid()
        c = make_uuid()
        session = make_async_session(execute_all=[(a, b), (c, a)])

        counts = run(relationships.counts_for_events(session, [a, b]))

        assert counts == {a: 2, b: 1}


class TestBulkUpsertAndLiveMergeEvents:
    def test_upsert_relationships_rejects_self_loop_and_skips_empty(self):
        session = make_async_session()
        run(relationships.upsert_relationships(session, (), now=NOW))
        session.execute.assert_not_awaited()

        same_id = make_uuid()
        with pytest.raises(ValueError, match="distinct"):
            run(
                relationships.upsert_relationships(
                    session,
                    [
                        relationships.RelationshipWrite(
                            source_event_id=same_id,
                            target_event_id=same_id,
                            relationship_type=EventRelationshipType.RELATED,
                            confidence=0.8,
                            rationale="Self",
                            pair_hash="h",
                        )
                    ],
                    now=NOW,
                )
            )

    def test_upsert_relationships_dedups_pairs_in_one_on_conflict_statement(self):
        src = make_uuid()
        tgt = make_uuid()
        session = make_async_session()

        run(
            relationships.upsert_relationships(
                session,
                [
                    relationships.RelationshipWrite(
                        source_event_id=src,
                        target_event_id=tgt,
                        relationship_type=EventRelationshipType.RELATED,
                        confidence=0.7,
                        rationale="First",
                        pair_hash="h1",
                    ),
                    relationships.RelationshipWrite(
                        source_event_id=tgt,
                        target_event_id=src,
                        relationship_type=EventRelationshipType.CAUSED,
                        confidence=1.2,
                        rationale="  Reversed   winner  ",
                        pair_hash="h2",
                    ),
                ],
                now=NOW,
            )
        )

        assert session.execute.await_count == 1
        stmt = session.execute.call_args.args[0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "ON CONFLICT (least(source_event_id, target_event_id)" in sql
        assert "DO UPDATE SET" in sql
        assert stmt.compile(dialect=postgresql.dialect()).params["confidence_m0"] == 1.0
        assert (
            stmt.compile(dialect=postgresql.dialect()).params["rationale_m0"]
            == "Reversed winner"
        )

    def test_live_merge_events_loads_single_batch_by_id(self):
        from hermes_db.enums import EventStatus, ImpactLevel, SelectionTier

        assert run(relationships.live_merge_events(make_async_session(), ())) == {}

        ev_id = make_uuid()
        tid = make_uuid()
        row = SimpleNamespace(
            id=ev_id,
            status=EventStatus.ACTIVE,
            merged_into_id=None,
            selection_tier=SelectionTier.PRIMARY,
            thread_id=tid,
            article_count=4,
            importance_score=72.0,
            first_reported_at=NOW.replace(tzinfo=None),
            impact_level=ImpactLevel.MAJOR,
            event_time=None,
        )
        session = make_async_session(execute_all=[row])

        result = run(relationships.live_merge_events(session, [ev_id, ev_id]))

        assert session.execute.await_count == 1
        assert result[ev_id].thread_id == tid
        assert result[ev_id].first_reported_at == NOW
        assert result[ev_id].impact_level == ImpactLevel.MAJOR
