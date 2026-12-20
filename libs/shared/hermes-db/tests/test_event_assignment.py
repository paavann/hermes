"""Unit tests for :mod:`hermes_db.queries.events.assignment`."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from conftest import make_async_session, run
from sqlalchemy.dialects import postgresql

from hermes_db.enums import (
    ArticleCategory,
    EventForm,
    EventScope,
)
from hermes_db.queries.events.assignment import (
    AssignableArticle,
    EventCandidate,
    get_event_candidates,
    get_event_candidates_by_ids,
    get_unclustered_articles,
)


def test_get_unclustered_articles_maps_full_row() -> None:
    article_id = uuid.uuid4()
    published_at = datetime(2026, 5, 1, 10, 0)
    event_time = datetime(2026, 5, 1, 8, 30, tzinfo=UTC)
    since = datetime(2026, 4, 24, 0, 0)
    row = SimpleNamespace(
        id=article_id,
        title="Summit opens in Geneva",
        feed_summary="Leaders met for talks.",
        published_at=published_at,
        embedding_model="text-embedding-3",
        fact="Leaders opened talks in Geneva.",
        event_time=event_time,
        category="POLITICS",
        event_form="POLICY_ACTION",
        severity=3,
        scope="GLOBAL",
        entities=[{"name": "Geneva", "kind": "LOCATION"}],
        locations=[{"name": "Geneva", "country_code": "CH"}],
    )
    session = make_async_session(execute_all=[row])

    result = run(get_unclustered_articles(session, since=since, limit=25))

    assert len(result) == 1
    article = result[0]
    assert isinstance(article, AssignableArticle)
    assert article.id == article_id
    assert article.published_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert article.event_time == event_time
    assert article.embedding_model == "text-embedding-3"
    assert article.category is ArticleCategory.POLITICS
    assert article.event_form is EventForm.POLICY_ACTION
    assert article.severity == 3
    assert article.scope is EventScope.GLOBAL
    assert article.entities == ({"name": "Geneva", "kind": "LOCATION"},)
    assert article.locations == ({"name": "Geneva", "country_code": "CH"},)

    stmt = session.execute.call_args.args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "LATERAL" in compiled
    assert "sources" not in compiled
    assert "articles.embedding " not in compiled
    assert "coalesce(" in compiled
    assert "LIMIT" in compiled


def test_get_unclustered_articles_defaults_nullable_fields() -> None:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        title="Update",
        feed_summary=None,
        published_at=None,
        embedding_model=None,
        fact="An update occurred.",
        event_time=None,
        category=None,
        event_form=None,
        severity=None,
        scope=None,
        entities=None,
        locations=None,
    )
    session = make_async_session(execute_all=[row])

    result = run(get_unclustered_articles(session, limit=10))

    assert len(result) == 1
    article = result[0]
    assert article.published_at is None
    assert article.event_time is None
    assert article.embedding_model is None
    assert article.category is ArticleCategory.OTHER
    assert article.event_form is None
    assert article.severity is None
    assert article.scope is None
    assert article.entities == ()
    assert article.locations == ()


def test_get_event_candidates_batches_and_deduplicates_events() -> None:
    article_a = AssignableArticle(
        id=uuid.uuid4(),
        title="Summit opens",
        fact="Leaders opened talks.",
        embedding_model="text-embedding-3",
        locations=({"name": "Geneva", "country_code": "CH"},),
    )
    article_b = AssignableArticle(
        id=uuid.uuid4(),
        title="Talks continue",
        fact="Delegations met again.",
        embedding_model=None,
        locations=(),
    )
    event_id = uuid.uuid4()
    pair_result = MagicMock()
    pair_result.all.return_value = [
        (article_a.id, event_id, 0.88),
        (article_b.id, event_id, 0.0),
    ]
    event_row = SimpleNamespace(
        id=event_id,
        ai_headline="Geneva talks begin",
        ai_summary="Talks began.",
        category="POLITICS",
        scope="GLOBAL",
        event_time=datetime(2026, 5, 1, 9, 0),
        latest_published_at=None,
        country_code="CH",
        latitude=46.2,
        longitude=6.14,
        member_hash="abc",
        locations=None,
    )
    event_result = MagicMock()
    event_result.all.return_value = [event_row]
    sig_result = MagicMock()
    sig_result.all.return_value = [(event_id, [{"name": "Geneva"}], "POLICY_ACTION")]

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[pair_result, event_result, sig_result])

    result = run(get_event_candidates(session, [article_a, article_b]))

    assert len(result[article_a.id]) == 1
    assert len(result[article_b.id]) == 1
    cand_a = result[article_a.id][0]
    cand_b = result[article_b.id][0]
    assert isinstance(cand_a, EventCandidate)
    assert cand_a.embedding_similarity == 0.88
    assert cand_b.embedding_similarity == 0.0
    assert cand_a.entities == frozenset({"geneva"})
    assert cand_a.event_form is EventForm.POLICY_ACTION
    assert cand_a.locations == ()
    assert cand_a.event_time == datetime(2026, 5, 1, 9, 0, tzinfo=UTC)

    pair_sql = str(
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    event_sql = str(
        session.execute.call_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    sig_sql = str(
        session.execute.call_args_list[2].args[0].compile(dialect=postgresql.dialect())
    )
    assert "JOIN LATERAL" in pair_sql
    assert "FROM events, articles" not in pair_sql
    assert "events.embedding_model =" in pair_sql
    assert "events.country_code =" in pair_sql
    lateral_sql = pair_sql.split("JOIN LATERAL", 1)[1]
    assert "ORDER BY embedding_similarity DESC, events.last_updated_at DESC" in lateral_sql
    assert lateral_sql.rfind("ORDER BY") < lateral_sql.rfind("LIMIT")
    assert "events.embedding," not in event_sql
    assert "LATERAL" in sig_sql


def test_get_event_candidates_handles_empty_batch_and_no_matches() -> None:
    session = make_async_session(execute_all=[])
    assert run(get_event_candidates(session, [])) == {}
    session.execute.assert_not_called()

    article = AssignableArticle(
        id=uuid.uuid4(),
        title="Global briefing",
        fact="Briefing occurred.",
        embedding_model=None,
        locations=(),
    )
    result = run(get_event_candidates(session, [article]))
    assert result == {article.id: []}
    assert session.execute.call_count == 1


def test_get_event_candidates_by_ids_scores_subset_in_sql() -> None:
    empty_session = make_async_session()
    article = AssignableArticle(
        id=uuid.uuid4(),
        title="Summit opens",
        fact="Leaders opened talks.",
        embedding_model="text-embedding-3",
        locations=(),
    )
    assert run(get_event_candidates_by_ids(empty_session, article, [])) == []
    empty_session.execute.assert_not_called()

    event_id = uuid.uuid4()
    row = SimpleNamespace(
        id=event_id,
        ai_headline="Geneva talks begin",
        ai_summary="Talks began.",
        category="POLITICS",
        scope="GLOBAL",
        event_time=datetime(2026, 5, 1, 9, 0),
        latest_published_at=None,
        country_code="CH",
        latitude=46.2,
        longitude=6.14,
        member_hash=None,
        embedding_similarity=0.91,
        locations=None,
    )
    event_result = MagicMock()
    event_result.all.return_value = [row]
    sig_result = MagicMock()
    sig_result.all.return_value = [(event_id, [{"name": "Geneva"}], "POLICY_ACTION")]
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[event_result, sig_result])

    result = run(get_event_candidates_by_ids(session, article, [event_id, event_id]))

    assert len(result) == 1
    assert result[0].id == event_id
    assert result[0].embedding_similarity == 0.91
    assert result[0].entities == frozenset({"geneva"})
    sql = str(
        session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    assert "events.id IN" in sql
    assert "AS embedding_similarity" in sql


def test_get_event_candidates_aggregates_member_signals_and_empty_defaults() -> None:
    article = AssignableArticle(
        id=uuid.uuid4(),
        title="Market blast",
        fact="Explosion reported.",
        embedding_model=None,
        locations=(),
    )
    event_with_members = uuid.uuid4()
    event_without_members = uuid.uuid4()

    pair_result = MagicMock()
    pair_result.all.return_value = [
        (article.id, event_with_members, 0.0),
        (article.id, event_without_members, 0.0),
    ]

    def _row(eid: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(
            id=eid,
            ai_headline="Blast",
            ai_summary=None,
            category="CONFLICT",
            scope=EventScope.CITY,
            event_time=None,
            latest_published_at=None,
            country_code=None,
            latitude=None,
            longitude=None,
            member_hash=None,
            locations=[],
        )

    event_result = MagicMock()
    event_result.all.return_value = [
        _row(event_with_members),
        _row(event_without_members),
    ]
    sig_result = MagicMock()
    sig_result.all.return_value = [
        (event_with_members, [{"name": " Kyiv "}, {"name": ""}], "INCIDENT"),
        (event_with_members, [{"name": "kyiv"}, {"name": "Market"}], "STATEMENT"),
        (event_with_members, None, "INCIDENT"),
    ]
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[pair_result, event_result, sig_result])

    result = run(get_event_candidates(session, [article]))

    cands = {c.id: c for c in result[article.id]}
    assert cands[event_with_members].entities == frozenset({"kyiv", "market"})
    assert cands[event_with_members].event_form is EventForm.INCIDENT
    assert cands[event_without_members].entities == frozenset()
    assert cands[event_without_members].event_form is None
