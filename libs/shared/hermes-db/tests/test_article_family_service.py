"""Tests for hermes_db.queries.articles.family."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from conftest import make_async_session, make_uuid, run

from hermes_db.queries.articles import (
    ArticleFamilyAssignment,
    FamilyCreation,
    FamilyEmbeddingQuery,
    FamilyUpdate,
)
from hermes_db.queries.articles import family as family_queries
from hermes_db.queries.articles.family import FamilyEmbeddingMatch


NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


class TestRecentCandidates:
    def test_maps_rows_and_casts_embedding(self):
        family_id = make_uuid()
        representative_id = make_uuid()
        row = SimpleNamespace(
            id=family_id,
            representative_article_id=representative_id,
            title_simhash="0" * 16,
            body_simhash="1" * 16,
            primary_origin_group="example",
            representative_time=NOW,
            embedding=[0.25, 0.5],
        )
        session = make_async_session(execute_all=[row])

        candidates = run(
            family_queries.recent_candidates(
                session,
                since=NOW,
                limit=100,
            )
        )

        assert len(candidates) == 1
        assert candidates[0].family_id == family_id
        assert candidates[0].representative_article_id == representative_id
        assert candidates[0].representative_embedding == (0.25, 0.5)
        assert candidates[0].representative_time == NOW

        sql = str(session.execute.call_args.args[0])
        assert "articles.embedding" in sql
        assert "article_embeddings" not in sql

    def test_missing_embedding_stays_none(self):
        row = SimpleNamespace(
            id=make_uuid(),
            representative_article_id=None,
            title_simhash="0" * 16,
            body_simhash=None,
            primary_origin_group="example",
            representative_time=NOW,
            embedding=None,
        )
        session = make_async_session(execute_all=[row])

        candidates = run(
            family_queries.recent_candidates(
                session,
                since=NOW,
                limit=10,
            )
        )

        assert candidates[0].representative_embedding is None
        assert candidates[0].representative_article_id is None

    def test_metadata_only_skips_embedding_and_limit_when_requested(self):
        family_id = make_uuid()
        row = SimpleNamespace(
            id=family_id,
            representative_article_id=make_uuid(),
            title_simhash="0" * 16,
            body_simhash=None,
            primary_origin_group="example",
            representative_time=NOW,
        )
        session = make_async_session(execute_all=[row])

        candidates = run(
            family_queries.recent_candidates(
                session,
                since=NOW,
                limit=None,
                include_embeddings=False,
            )
        )

        assert len(candidates) == 1
        assert candidates[0].family_id == family_id
        assert candidates[0].representative_embedding is None

        sql = str(session.execute.call_args.args[0])
        assert "articles.embedding" not in sql
        assert "LIMIT" not in sql


class TestFindEmbeddingMatches:
    def test_empty_embedding_skips_query(self):
        session = make_async_session()

        matches = run(
            family_queries.find_embedding_matches(
                session,
                [FamilyEmbeddingQuery(make_uuid(), [], NOW)],
                since=NOW - timedelta(days=7),
                min_similarity=0.97,
                max_day_delta=timedelta(hours=36),
            )
        )

        assert matches == {}
        session.execute.assert_not_awaited()

    def test_empty_queries_skip_query(self):
        session = make_async_session()

        matches = run(
            family_queries.find_embedding_matches(
                session,
                [],
                since=NOW - timedelta(days=7),
                min_similarity=0.97,
                max_day_delta=timedelta(hours=36),
            )
        )

        assert matches == {}
        session.execute.assert_not_awaited()

    def test_maps_matches_by_query_article_id(self):
        article_id = make_uuid()
        unmatched_id = make_uuid()
        family_id = make_uuid()
        session = make_async_session(
            execute_all=[
                SimpleNamespace(
                    article_id=article_id,
                    family_id=family_id,
                    similarity=0.985,
                    representative_time=NOW,
                ),
                SimpleNamespace(
                    article_id=unmatched_id,
                    family_id=None,
                    similarity=None,
                    representative_time=None,
                ),
            ]
        )

        matches = run(
            family_queries.find_embedding_matches(
                session,
                [
                    FamilyEmbeddingQuery(article_id, [1.0, 0.0, 0.0], NOW),
                    FamilyEmbeddingQuery(unmatched_id, [0.0, 1.0, 0.0], None),
                ],
                since=NOW - timedelta(days=7),
                min_similarity=0.97,
                max_day_delta=timedelta(hours=36),
            )
        )

        assert matches == {
            article_id: FamilyEmbeddingMatch(
                family_id=family_id,
                similarity=0.985,
                representative_time=NOW,
            )
        }
        session.execute.assert_awaited_once()
        stmt = session.execute.call_args.args[0]
        sql = str(stmt)
        assert "articles.embedding <=>" in sql
        assert "LEFT OUTER JOIN LATERAL" in sql
        assert "ORDER BY similarity DESC" in sql
        assert "LIMIT" in sql
        assert "family_match_queries.event_time IS NULL" in sql
        params = stmt.compile().params
        assert params["param_1"] == article_id
        assert params["param_3"] == NOW
        assert params["param_6"] is None
        assert 0.97 in params.values()
        assert NOW - timedelta(days=7) in params.values()
        assert timedelta(hours=36) in params.values()


class TestApplyFamilyAssignments:
    def test_empty_input_does_not_query(self):
        session = make_async_session()

        run(family_queries.apply_family_assignments(session))
        session.execute.assert_not_awaited()

    def test_inserts_creations_batch(self):
        article_ids = [make_uuid(), make_uuid()]
        family_ids = [make_uuid(), make_uuid()]
        session = make_async_session()

        run(
            family_queries.apply_family_assignments(
                session,
                creations=[
                    FamilyCreation(
                        family_id=family_ids[0],
                        representative_article_id=article_ids[0],
                        title_simhash="a" * 16,
                        body_simhash="b" * 16,
                        origin_group="example",
                    ),
                    FamilyCreation(
                        family_id=family_ids[1],
                        representative_article_id=article_ids[1],
                        title_simhash="c" * 16,
                        body_simhash=None,
                        origin_group="wire",
                        member_count=2,
                    ),
                ],
            )
        )

        session.execute.assert_awaited_once()
        stmt = session.execute.call_args.args[0]
        assert "INSERT INTO article_families" in str(stmt)
        params = stmt.compile().params
        assert params["id_m0"] == family_ids[0]
        assert params["representative_article_id_m0"] == article_ids[0]
        assert params["title_simhash_m0"] == "a" * 16
        assert params["body_simhash_m0"] == "b" * 16
        assert params["primary_origin_group_m0"] == "example"
        assert params["member_count_m0"] == 1
        assert params["id_m1"] == family_ids[1]
        assert params["representative_article_id_m1"] == article_ids[1]
        assert params["title_simhash_m1"] == "c" * 16
        assert params["body_simhash_m1"] is None
        assert params["primary_origin_group_m1"] == "wire"
        assert params["member_count_m1"] == 2

    def test_updates_members_and_conditionally_adopts_representative(self):
        family_ids = [make_uuid(), make_uuid()]
        adopted_article_id = make_uuid()
        session = make_async_session()

        run(
            family_queries.apply_family_assignments(
                session,
                updates=[
                    FamilyUpdate(
                        family_id=family_ids[0],
                        added_members=2,
                        representative_article_id=adopted_article_id,
                        title_simhash="a" * 16,
                        body_simhash="b" * 16,
                        origin_group="example",
                    ),
                    FamilyUpdate(
                        family_id=family_ids[1],
                        added_members=1,
                    ),
                ],
            )
        )

        session.execute.assert_awaited_once()
        stmt = session.execute.call_args.args[0]
        sql = str(stmt)
        assert "UPDATE article_families SET" in sql
        assert (
            "member_count=(article_families.member_count + "
            "family_updates.added_members)" in sql
        )
        assert "CASE WHEN (family_updates.representative_article_id IS NOT NULL)" in sql
        params = stmt.compile().params
        assert params["param_1"] == family_ids[0]
        assert params["param_2"] == 2
        assert params["param_3"] == adopted_article_id
        assert params["param_4"] == "a" * 16
        assert params["param_5"] == "b" * 16
        assert params["param_6"] == "example"
        assert params["param_7"] == family_ids[1]
        assert params["param_8"] == 1
        assert params["param_9"] is None
        assert params["param_10"] is None
        assert params["param_11"] is None
        assert params["param_12"] is None

    def test_assigns_articles_batch(self):
        family_id = make_uuid()
        article_ids = [make_uuid(), make_uuid()]
        session = make_async_session()

        run(
            family_queries.apply_family_assignments(
                session,
                assignments=[
                    ArticleFamilyAssignment(article_ids[0], family_id),
                    ArticleFamilyAssignment(article_ids[1], family_id),
                ],
            )
        )

        session.execute.assert_awaited_once()
        stmt = session.execute.call_args.args[0]
        assert "UPDATE articles SET family_id=family_assignments.family_id" in str(stmt)
        params = stmt.compile().params
        assert params["param_1"] == article_ids[0]
        assert params["param_2"] == family_id
        assert params["param_3"] == article_ids[1]
        assert params["param_4"] == family_id

    def test_applies_creations_then_updates_then_assignments(self):
        article_id = make_uuid()
        family_id = make_uuid()
        session = make_async_session()

        run(
            family_queries.apply_family_assignments(
                session,
                creations=[
                    FamilyCreation(
                        family_id=family_id,
                        representative_article_id=article_id,
                        title_simhash="a" * 16,
                        body_simhash=None,
                        origin_group="example",
                    )
                ],
                updates=[FamilyUpdate(family_id=family_id, added_members=1)],
                assignments=[ArticleFamilyAssignment(article_id, family_id)],
            )
        )

        assert session.execute.await_count == 3
        statements = [call.args[0] for call in session.execute.call_args_list]
        assert "INSERT INTO article_families" in str(statements[0])
        assert "UPDATE article_families" in str(statements[1])
        assert "UPDATE articles SET family_id=" in str(statements[2])


class TestListForArticles:
    def test_empty_input_does_not_query(self):
        session = make_async_session()

        assert run(family_queries.list_for_articles(session, [])) == []
        session.execute.assert_not_awaited()

    def test_returns_joined_families(self):
        families = [object(), object()]
        session = make_async_session(execute_scalars=families)

        assert run(
            family_queries.list_for_articles(
                session,
                [make_uuid(), make_uuid()],
            )
        ) == families
