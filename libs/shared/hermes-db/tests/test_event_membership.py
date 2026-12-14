"""Unit tests for :mod:`hermes_db.queries.events.membership`."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from conftest import make_async_session, run
from sqlalchemy.dialects import postgresql

from hermes_db.enums import (
    ArticleCertainty,
    ArticleType,
    AssignmentMethod,
    CredibilityTier,
    IngestStatus,
    VerificationStatus,
)
from hermes_db.queries.events.membership import (
    EventAggregate,
    MemberRecord,
    add_member,
    current_members,
    recompute,
)


def test_current_members_maps_rows_without_embeddings() -> None:
    event_id = uuid.uuid4()
    article_id = uuid.uuid4()
    family_id = uuid.uuid4()
    source_id = uuid.uuid4()
    row = SimpleNamespace(
        event_id=event_id,
        article_id=article_id,
        family_id=family_id,
        source_id=source_id,
        source_name="Example Wire",
        source_origin_group="wire",
        source_slug="example-wire",
        source_credibility="TIER_1",
        published_at=datetime(2026, 5, 1, 10, 0),
        fact="Talks opened.",
        certainty="CONFIRMED",
        consequence=4,
        specificity=5,
        article_type="BREAKING",
        scale_facts={"count": 3},
        entities=[{"name": "Geneva"}],
        locations=[{"name": "Geneva", "country_code": "CH"}],
    )
    session = make_async_session(execute_all=[row])

    members = run(current_members(session, [event_id]))

    assert len(members) == 1
    member = members[0]
    assert isinstance(member, MemberRecord)
    assert member.event_id == event_id
    assert member.article_id == article_id
    assert member.source_credibility is CredibilityTier.TIER_1
    assert member.certainty is ArticleCertainty.CONFIRMED
    assert member.article_type is ArticleType.BREAKING
    assert member.published_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert member.scale_facts == (("count", 3),)
    assert member.entities == ({"name": "Geneva"},)
    assert member.locations == ({"name": "Geneva", "country_code": "CH"},)

    sql = str(
        session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    )
    assert "LATERAL" in sql
    assert "articles.embedding" not in sql
    assert "input_quality" not in sql


def test_recompute_averages_embeddings_in_sql() -> None:
    event_id = uuid.uuid4()
    family_id = uuid.uuid4()
    member_row = SimpleNamespace(
        event_id=event_id,
        article_id=uuid.uuid4(),
        family_id=family_id,
        source_id=uuid.uuid4(),
        source_name="Example Wire",
        source_origin_group="wire",
        source_slug="example-wire",
        source_credibility=CredibilityTier.TIER_1,
        published_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        fact="Talks opened.",
        certainty=ArticleCertainty.CONFIRMED,
        consequence=4,
        specificity=5,
        article_type=ArticleType.BREAKING,
        scale_facts={},
        entities=[],
        locations=[],
    )
    members_res = MagicMock()
    members_res.all.return_value = [member_row]
    family_res = MagicMock()
    family_res.all.return_value = [
        SimpleNamespace(id=family_id, primary_origin_group="wire")
    ]
    update_res = MagicMock()

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[members_res, family_res, update_res])

    aggregate = run(recompute(session, event_id))

    assert isinstance(aggregate, EventAggregate)
    assert aggregate.article_count == 1
    assert aggregate.family_count == 1
    assert aggregate.verification_status is VerificationStatus.SINGLE_SOURCE

    update_sql = str(
        session.execute.call_args_list[2].args[0].compile(dialect=postgresql.dialect())
    )
    assert "avg(articles.embedding)" in update_sql
    assert "UPDATE events" in update_sql


def test_add_member_can_finalize_article_in_same_update() -> None:
    session = make_async_session()
    event_id = uuid.uuid4()
    article_id = uuid.uuid4()

    run(
        add_member(
            session,
            event_id=event_id,
            article_id=article_id,
            method=AssignmentMethod.AUTO,
            confidence=0.9,
            score_breakdown={"band": "auto"},
            ingest_status=IngestStatus.CLUSTERED,
        )
    )

    session.add.assert_called_once()
    session.execute.assert_awaited_once()
    stmt = session.execute.call_args.args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "UPDATE articles" in compiled
    assert "ingest_status" in compiled
    assert "claimed_at" in compiled
