"""Tests for hermes_db.services.thread — ThreadService.

All tests use a mocked AsyncSession so no database is involved.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from conftest import make_async_session, make_uuid, run
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import CursorResult

from hermes_db.enums import ThreadKind, ThreadStatus
from hermes_db.models.events.thread import Thread
from hermes_db.services.thread import (
    ThreadEventSnapshot,
    ThreadService,
    ThreadSpec,
    normalize_name,
)


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _exec_result(rows: list[object]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


class TestCreateThread:
    def test_adds_and_flushes_thread(self):
        session = make_async_session()
        svc = ThreadService(session)

        thread = run(svc.create_thread("Red Sea shipping disruptions"))

        session.add.assert_called_once_with(thread)
        session.flush.assert_awaited_once()
        assert isinstance(thread, Thread)
        assert thread.kind == ThreadKind.DEVELOPING
        assert Thread.status.default.arg == ThreadStatus.ACTIVE
        assert thread.entities == []
        assert thread.keywords == []

    def test_passes_optional_fields(self):
        session = make_async_session()
        svc = ThreadService(session)

        thread = run(
            svc.create_thread(
                "Election monitoring",
                kind=ThreadKind.TOPIC,
                description="Tracking vote-count disputes.",
                entities=[{"name": "Election Commission", "type": "org"}],
                keywords=["election", "recount"],
            )
        )

        assert thread.kind == ThreadKind.TOPIC
        assert thread.description == "Tracking vote-count disputes."
        assert thread.entities == [{"name": "Election Commission", "type": "org"}]
        assert thread.keywords == ["election", "recount"]


class TestCreateThreads:
    def test_adds_all_and_flushes_once(self):
        session = make_async_session()
        session.add_all = MagicMock()
        svc = ThreadService(session)

        threads = run(
            svc.create_threads(
                [
                    ThreadSpec(name="Thread one"),
                    ThreadSpec(name="Thread two", kind=ThreadKind.TOPIC),
                ]
            )
        )

        assert len(threads) == 2
        session.add_all.assert_called_once_with(threads)
        session.flush.assert_awaited_once()
        assert run(svc.create_threads([])) == []


class TestGetThread:
    def test_uses_session_get(self):
        stored = MagicMock(spec=Thread)
        session = make_async_session(get_return=stored)
        svc = ThreadService(session)
        thread_id = make_uuid()

        assert run(svc.get_thread(thread_id)) is stored
        session.get.assert_awaited_once_with(Thread, thread_id)


class TestAssignEvent:
    def test_returns_true_when_event_updated(self):
        session = make_async_session()
        result = MagicMock(spec=CursorResult)
        result.rowcount = 1
        session.execute.return_value = result
        svc = ThreadService(session)
        event_id = make_uuid()
        thread_id = make_uuid()

        assert run(svc.assign_event(event_id, thread_id)) is True

        event_stmt = session.execute.call_args_list[0].args[0]
        params = event_stmt.compile().params
        assert params["id_1"] == event_id
        assert params["thread_id"] == thread_id

    def test_returns_false_when_event_missing(self):
        session = make_async_session()
        result = MagicMock(spec=CursorResult)
        result.rowcount = 0
        session.execute.return_value = result
        svc = ThreadService(session)

        assert run(svc.assign_event(make_uuid(), make_uuid())) is False


class TestAssignEvents:
    def test_batches_updates_and_recomputes_many_once(self):
        session = make_async_session()
        svc = ThreadService(session)
        svc.recompute_many = AsyncMock(return_value=[])
        e1, e2, e3 = make_uuid(), make_uuid(), make_uuid()
        t1, t2 = make_uuid(), make_uuid()

        run(svc.assign_events([(e1, t1), (e2, t1), (e3, t2)], now=NOW))

        assert session.execute.await_count == 2
        assign_sql = str(
            session.execute.call_args_list[0]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "thread_assignments" in assign_sql
        svc.recompute_many.assert_awaited_once_with([t1, t2], now=NOW)


def _snapshot(
    *,
    entities: frozenset[str] = frozenset(),
    embedding_model: str | None = "test-embed",
) -> ThreadEventSnapshot:
    return ThreadEventSnapshot(
        id=make_uuid(),
        ai_headline="Explosion hits market",
        ai_summary="An explosion struck the central market.",
        category="CONFLICT",
        event_time=NOW,
        latest_published_at=NOW,
        first_reported_at=NOW,
        importance_score=70.0,
        embedding_model=embedding_model,
        entities=entities,
        locations=("Kyiv",),
    )


def _candidate_row(
    *,
    thread_id: object,
    entities: list[dict[str, object]],
    last_event_at: datetime | None = NOW,
    embedding_model: str | None = "test-embed",
) -> MagicMock:
    row = MagicMock()
    row.id = thread_id
    row.name = "Kyiv strikes"
    row.description = "Tracking strikes on Kyiv."
    row.kind = ThreadKind.DEVELOPING
    row.status = ThreadStatus.ACTIVE
    row.last_event_at = last_event_at
    row.importance = 60.0
    row.event_count = 3
    row.embedding_model = embedding_model
    row.entities = entities
    return row


class TestNormalizeName:
    def test_casefolds_and_collapses_whitespace(self):
        assert normalize_name("  Red   Sea\nShipping ") == "red sea shipping"

    def test_truncates_to_255_characters(self):
        assert len(normalize_name("x" * 400)) == 255


class TestUnthreadedEvents:
    def test_hydrates_without_embedding_or_coordinates(self):
        ev_id = make_uuid()
        ev_row = SimpleNamespace(
            id=ev_id,
            ai_headline="Headline",
            ai_summary="Summary",
            category="CONFLICT",
            event_time=NOW,
            latest_published_at=NOW,
            first_reported_at=NOW,
            importance_score=75.0,
            embedding_model="test-embed",
        )
        label_row = SimpleNamespace(
            event_id=ev_id,
            entities=[{"name": " Kyiv "}],
            locations=[{"name": "Kyiv"}],
        )
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[_exec_result([ev_row]), _exec_result([label_row])]
        )
        svc = ThreadService(session)

        snapshots = run(svc.unthreaded_events(limit=50))

        assert len(snapshots) == 1
        assert snapshots[0].entities == frozenset({"kyiv"})
        assert snapshots[0].locations == ("Kyiv",)

        ev_sql = str(
            session.execute.call_args_list[0]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "embedding " not in ev_sql.split("FROM")[0]
        assert "ST_X" not in ev_sql
        label_sql = str(
            session.execute.call_args_list[1]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "JOIN LATERAL" in label_sql


class TestRankedCandidates:
    def test_ranks_embedding_and_entity_overlap(self):
        thread_id = make_uuid()
        event = _snapshot(entities=frozenset({"kyiv"}))
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(
                    [_candidate_row(thread_id=thread_id, entities=[{"name": "Kyiv"}])]
                ),
                _exec_result(
                    [
                        SimpleNamespace(
                            event_id=event.id, thread_id=thread_id, similarity=1.0
                        )
                    ]
                ),
            ]
        )
        svc = ThreadService(session)

        matches = run(svc.ranked_candidates(event))

        assert len(matches) == 1
        match = matches[0]
        assert match.candidate.id == thread_id
        assert match.embedding_similarity == 1.0
        assert match.entity_similarity == 1.0
        assert match.score == 1.0

        pool_sql = str(
            session.execute.call_args_list[0]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "threads.embedding " not in pool_sql.split("FROM")[0]
        sim_sql = str(
            session.execute.call_args_list[1]
            .args[0]
            .compile(dialect=postgresql.dialect())
        )
        assert "<=>" in sim_sql or "cosine_distance" in sim_sql

    def test_skips_embedding_from_other_model(self):
        thread_id = make_uuid()
        event = _snapshot(entities=frozenset({"kyiv"}))
        session = make_async_session(
            execute_all=[
                _candidate_row(
                    thread_id=thread_id,
                    entities=[{"name": "Kyiv"}],
                    embedding_model="other-model",
                )
            ]
        )
        svc = ThreadService(session)

        matches = run(svc.ranked_candidates(event))

        assert matches[0].embedding_similarity == 0.0
        assert matches[0].score == 0.3

    def test_batch_ranks_multiple_events_with_one_pool_load(self):
        low_id = make_uuid()
        high_id = make_uuid()
        ev1 = _snapshot(entities=frozenset({"kyiv"}))
        ev2 = _snapshot(entities=frozenset())
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(
                    [
                        _candidate_row(thread_id=low_id, entities=[]),
                        _candidate_row(thread_id=high_id, entities=[{"name": "Kyiv"}]),
                    ]
                ),
                _exec_result(
                    [
                        SimpleNamespace(
                            event_id=ev1.id, thread_id=low_id, similarity=0.0
                        ),
                        SimpleNamespace(
                            event_id=ev1.id, thread_id=high_id, similarity=1.0
                        ),
                        SimpleNamespace(
                            event_id=ev2.id, thread_id=low_id, similarity=0.8
                        ),
                    ]
                ),
            ]
        )
        svc = ThreadService(session)

        ranked = run(svc.batch_ranked_candidates([ev1, ev2]))

        assert session.execute.await_count == 2
        assert [match.candidate.id for match in ranked[ev1.id]] == [high_id, low_id]
        assert ranked[ev2.id][0].candidate.id == low_id


class TestRecompute:
    def test_updates_counts_entities_keywords_and_sql_centroid(self):
        thread = MagicMock(spec=Thread)
        thread.name = "Kyiv strikes"
        thread.id = make_uuid()

        event_id = make_uuid()
        row = MagicMock()
        row.id = event_id
        row.thread_id = thread.id
        row.importance_score = 80.0
        row.event_time = NOW
        row.latest_published_at = NOW
        row.first_reported_at = NOW

        label_row = SimpleNamespace(
            event_id=event_id,
            entities=[{"name": "Kyiv", "kind": "LOCATION"}],
            fact="Explosion reported in the capital.",
        )

        session = AsyncMock()
        session.get = AsyncMock(return_value=thread)
        session.execute = AsyncMock(
            side_effect=[
                _exec_result([SimpleNamespace(id=thread.id, name=thread.name)]),
                _exec_result([row]),
                _exec_result([label_row]),
                MagicMock(),
            ]
        )

        svc = ThreadService(session)
        result = run(svc.recompute(thread.id, now=NOW))

        assert result is thread
        update_stmt = session.execute.call_args_list[3].args[0]
        compiled = update_stmt.compile(dialect=postgresql.dialect())
        update_sql = str(compiled)
        assert "UPDATE threads" in update_sql
        assert "thread_stats" in update_sql
        assert "avg(events.embedding)" in update_sql
        assert 1 in compiled.params.values()
        assert 80.0 in compiled.params.values()
        assert "kyiv strikes" in compiled.params.values()

    def test_recompute_many_batches_multiple_threads_in_four_queries(self):
        t1, t2 = make_uuid(), make_uuid()
        e1, e2 = make_uuid(), make_uuid()
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(
                    [
                        SimpleNamespace(id=t1, name="Thread One"),
                        SimpleNamespace(id=t2, name="Thread Two"),
                    ]
                ),
                _exec_result(
                    [
                        SimpleNamespace(
                            id=e1,
                            thread_id=t1,
                            importance_score=70.0,
                            event_time=NOW,
                            latest_published_at=NOW,
                            first_reported_at=NOW,
                        ),
                        SimpleNamespace(
                            id=e2,
                            thread_id=t2,
                            importance_score=50.0,
                            event_time=NOW,
                            latest_published_at=None,
                            first_reported_at=NOW,
                        ),
                    ]
                ),
                _exec_result(
                    [
                        SimpleNamespace(
                            event_id=e1,
                            entities=[{"name": "Kyiv", "kind": "LOCATION"}],
                            fact="Shelling hits power plant.",
                        ),
                        SimpleNamespace(
                            event_id=e2,
                            entities=[{"name": "Odesa", "kind": "LOCATION"}],
                            fact="Port operations resume.",
                        ),
                    ]
                ),
                MagicMock(),
            ]
        )

        updated = run(ThreadService(session).recompute_many([t1, t2, t1], now=NOW))

        assert updated == [t1, t2]
        assert session.execute.await_count == 4

    def test_returns_none_for_missing_thread(self):
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_exec_result([]))
        svc = ThreadService(session)

        assert run(svc.recompute(make_uuid(), now=NOW)) is None
        assert session.execute.await_count == 1


class TestRunLifecycle:
    def test_reports_dormant_and_ended_counts(self):
        session = make_async_session()
        dormant_result = MagicMock(spec=CursorResult)
        dormant_result.rowcount = 4
        ended_result = MagicMock(spec=CursorResult)
        ended_result.rowcount = 2
        session.execute = AsyncMock(side_effect=[dormant_result, ended_result])
        svc = ThreadService(session)

        counts = run(svc.run_lifecycle(now=NOW))

        assert counts == {"dormant": 4, "ended": 2}
        assert session.execute.await_count == 2

    def test_uses_configured_cutoffs(self):
        session = make_async_session()
        result = MagicMock(spec=CursorResult)
        result.rowcount = 0
        session.execute = AsyncMock(return_value=result)
        svc = ThreadService(session)

        counts = run(svc.run_lifecycle(now=NOW, dormant_days=3, ended_days=10))

        assert counts == {"dormant": 0, "ended": 0}
        first_stmt = session.execute.call_args_list[0].args[0]
        params = first_stmt.compile().params
        cutoff = next(
            value for key, value in params.items() if key.startswith("last_event_at")
        )
        assert cutoff == NOW - timedelta(days=3)


class TestCount:
    def test_counts_all_threads(self):
        session = make_async_session()
        session.scalar = AsyncMock(return_value=7)
        svc = ThreadService(session)

        assert run(svc.count()) == 7

    def test_counts_by_status(self):
        session = make_async_session()
        session.scalar = AsyncMock(return_value=3)
        svc = ThreadService(session)

        assert run(svc.count(ThreadStatus.DORMANT)) == 3
