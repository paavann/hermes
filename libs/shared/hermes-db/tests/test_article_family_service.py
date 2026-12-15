"""Tests for hermes_db.queries.articles.family."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from conftest import make_async_session, make_uuid, run

from hermes_db.models.articles.article_family import ArticleFamily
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


class TestFindBestEmbeddingMatch:
    def test_empty_embedding_skips_query(self):
        session = make_async_session()

        match = run(
            family_queries.find_best_embedding_match(
                session,
                embedding=[],
                since=NOW - timedelta(days=7),
                min_similarity=0.97,
                event_time=NOW,
                max_day_delta=timedelta(hours=36),
            )
        )

        assert match is None
        session.execute.assert_not_awaited()

    def test_returns_best_match_with_time_window_filter(self):
        family_id = make_uuid()
        row = SimpleNamespace(
            id=family_id,
            similarity=0.985,
            representative_time=NOW,
        )
        session = make_async_session()
        session.execute.return_value.first = MagicMock(return_value=row)

        match = run(
            family_queries.find_best_embedding_match(
                session,
                embedding=[1.0, 0.0, 0.0],
                since=NOW - timedelta(days=7),
                min_similarity=0.97,
                event_time=NOW,
                max_day_delta=timedelta(hours=36),
            )
        )

        assert match == FamilyEmbeddingMatch(
            family_id=family_id,
            similarity=0.985,
            representative_time=NOW,
        )
        sql = str(session.execute.call_args.args[0])
        assert "articles.embedding <=>" in sql
        assert "ORDER BY similarity DESC" in sql
        assert "LIMIT" in sql
        assert "IS NULL" in sql

    def test_omits_event_time_filter_when_none_and_handles_no_match(self):
        session = make_async_session()
        session.execute.return_value.first = MagicMock(return_value=None)

        match = run(
            family_queries.find_best_embedding_match(
                session,
                embedding=[1.0, 0.0],
                since=NOW - timedelta(days=7),
                min_similarity=0.97,
                event_time=None,
                max_day_delta=timedelta(hours=36),
            )
        )

        assert match is None
        sql = str(session.execute.call_args.args[0])
        assert "representative_time IS NULL" not in sql


class TestCreate:
    def test_adds_family_and_assigns_article(self):
        article_id = make_uuid()
        session = make_async_session()

        family_id = run(
            family_queries.create(
                session,
                article_id=article_id,
                title_simhash="a" * 16,
                body_simhash="b" * 16,
                origin_group="example",
            )
        )

        session.add.assert_called_once()
        family = session.add.call_args.args[0]
        assert isinstance(family, ArticleFamily)
        assert family.id == family_id
        assert family.representative_article_id == article_id
        assert family.title_simhash == "a" * 16
        assert family.body_simhash == "b" * 16
        assert family.primary_origin_group == "example"
        assert family.member_count == 1
        session.flush.assert_awaited_once()

        stmt = session.execute.call_args.args[0]
        params = stmt.compile().params
        assert params["family_id"] == family_id


class TestAddMember:
    def test_increments_count_and_assigns_article(self):
        family_id = make_uuid()
        article_id = make_uuid()
        session = make_async_session()

        run(
            family_queries.add_member(
                session,
                family_id=family_id,
                article_id=article_id,
                title_simhash="a" * 16,
                body_simhash=None,
                origin_group="example",
            )
        )

        assert session.execute.await_count == 2
        family_stmt = session.execute.call_args_list[0].args[0]
        family_params = family_stmt.compile().params
        assert family_id in family_params.values()
        assert "representative_article_id" not in family_params

        article_stmt = session.execute.call_args_list[1].args[0]
        article_params = article_stmt.compile().params
        assert article_params["family_id"] == family_id

    def test_can_adopt_earlier_representative(self):
        family_id = make_uuid()
        article_id = make_uuid()
        session = make_async_session()

        run(
            family_queries.add_member(
                session,
                family_id=family_id,
                article_id=article_id,
                title_simhash="a" * 16,
                body_simhash="b" * 16,
                origin_group="example",
                adopt_representative=True,
            )
        )

        family_stmt = session.execute.call_args_list[0].args[0]
        params = family_stmt.compile().params
        assert params["representative_article_id"] == article_id
        assert params["title_simhash"] == "a" * 16
        assert params["body_simhash"] == "b" * 16
        assert params["primary_origin_group"] == "example"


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
