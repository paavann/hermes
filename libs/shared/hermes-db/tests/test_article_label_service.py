"""Tests for hermes_db.queries.articles.label.

All tests use a mocked AsyncSession so no database is involved.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

from conftest import make_async_session, make_uuid, run

from hermes_db.enums import (
    ArticleCategory,
    ArticleCertainty,
    ArticleType,
    EventForm,
    EventScope,
)
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.queries.articles import LabelUpsert
from hermes_db.queries.articles import label as label_queries


class _Label:
    """Minimal ArticleLabelData implementation for tests."""

    def __init__(self) -> None:
        self.is_event = True
        self.article_type = ArticleType.BREAKING
        self.event_time = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
        self.severity = 4
        self.scope = EventScope.COUNTRY
        self.confidence = 0.91
        self.fact = "A magnitude 6.1 earthquake struck the coast."
        self.scale_facts = {"magnitude": 6.1}
        self.entities = [{"name": "Example City", "kind": "LOCATION"}]
        self.locations = [{"name": "Example City", "country_code": "EX"}]
        self.category = ArticleCategory.DISASTER
        self.event_form = EventForm.INCIDENT
        self.specificity = 5
        self.consequence = 4
        self.certainty = ArticleCertainty.REPORTED
        self.reject_reason = None
        self.input_hash = "a" * 64
        self.evidence_quote = "A magnitude 6.1 earthquake struck the coast."


class TestUpsertLabels:
    def test_inserts_batch_with_label_payload(self):
        article_id = make_uuid()
        session = make_async_session()

        run(
            label_queries.upsert_labels(
                session,
                [LabelUpsert(article_id, _Label())],
                prompt_version="label-v1",
                model="test/model",
            )
        )

        session.execute.assert_awaited_once()
        session.add.assert_not_called()
        stmt = session.execute.call_args.args[0]
        sql = str(stmt)
        assert "INSERT INTO article_labels" in sql
        assert "RETURNING" not in sql
        params = stmt.compile().params
        assert params["article_id_m0"] == article_id
        assert isinstance(params["id_m0"], uuid.UUID)
        assert params["id_m0"] != article_id
        assert params["prompt_version_m0"] == "label-v1"
        assert params["model_m0"] == "test/model"
        assert params["is_event_m0"] is True
        assert params["severity_m0"] == 4
        assert params["fact_m0"] == "A magnitude 6.1 earthquake struck the coast."
        assert params["scale_facts_m0"] == {"magnitude": 6.1}
        assert params["category_m0"] == ArticleCategory.DISASTER
        assert params["event_form_m0"] == EventForm.INCIDENT
        assert params["specificity_m0"] == 5
        assert params["consequence_m0"] == 4
        assert params["certainty_m0"] == ArticleCertainty.REPORTED
        assert params["input_hash_m0"] == "a" * 64
        assert params["evidence_quote_m0"] == (
            "A magnitude 6.1 earthquake struck the coast."
        )
        assert params["reject_reason_m0"] is None

    def test_conflict_update_keeps_ids_distinct_and_refreshes_labeled_at(self):
        first_id = make_uuid()
        second_id = make_uuid()
        session = make_async_session()

        run(
            label_queries.upsert_labels(
                session,
                [
                    LabelUpsert(first_id, _Label()),
                    LabelUpsert(second_id, _Label()),
                ],
                prompt_version="label-v1",
                model="test/model",
            )
        )

        stmt = session.execute.call_args.args[0]
        sql = str(stmt)
        assert (
            "ON CONFLICT ON CONSTRAINT uq_article_labels_article_prompt DO UPDATE SET"
            in sql
        )
        assert "labeled_at = now()" in sql
        params = stmt.compile().params
        assert params["id_m0"] != params["id_m1"]
        assert params["article_id_m0"] == first_id
        assert params["article_id_m1"] == second_id

    def test_empty_batch_does_not_query(self):
        session = make_async_session()

        run(
            label_queries.upsert_labels(
                session,
                [],
                prompt_version="label-v1",
                model="test/model",
            )
        )
        session.execute.assert_not_awaited()


class TestReadLabels:
    def test_get_label_returns_match(self):
        stored = MagicMock(spec=ArticleLabel)
        session = make_async_session(execute_scalar_one_or_none=stored)

        assert run(label_queries.get_label(session, make_uuid(), "label-v1")) is stored

    def test_get_label_returns_none_when_missing(self):
        session = make_async_session(execute_scalar_one_or_none=None)

        assert run(label_queries.get_label(session, make_uuid(), "label-v1")) is None

    def test_has_label_true(self):
        session = make_async_session(execute_scalar_one_or_none=make_uuid())

        assert run(label_queries.has_label(session, make_uuid(), "label-v1")) is True

    def test_has_label_false(self):
        session = make_async_session(execute_scalar_one_or_none=None)

        assert run(label_queries.has_label(session, make_uuid(), "label-v1")) is False

    def test_list_labels_returns_batch(self):
        labels = [MagicMock(spec=ArticleLabel), MagicMock(spec=ArticleLabel)]
        session = make_async_session(execute_scalars=labels)

        result = run(
            label_queries.list_labels(session, [make_uuid(), make_uuid()], "label-v1")
        )

        assert result == labels
        session.execute.assert_awaited_once()

    def test_list_labels_empty_input_does_not_query(self):
        session = make_async_session()

        assert run(label_queries.list_labels(session, [], "label-v1")) == []
        session.execute.assert_not_awaited()
