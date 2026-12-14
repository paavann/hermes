"""Unit tests for :mod:`hermes_db.services.cluster_decision`."""

from types import SimpleNamespace

from conftest import make_async_session, run
from sqlalchemy.dialects import postgresql

from hermes_db.enums import ClusterDecisionKind
from hermes_db.services.cluster_decision import (
    ClusterDecisionEntry,
    ClusterDecisionService,
)


def test_get_many_deduplicates_hashes_and_maps_results() -> None:
    empty_session = make_async_session()
    assert run(ClusterDecisionService(empty_session).get_many([])) == {}
    empty_session.execute.assert_not_called()

    row = SimpleNamespace(
        pair_hash="hash-1",
        decision=ClusterDecisionKind.SAME,
        confidence=0.91,
    )
    session = make_async_session(execute_scalars=[row])

    result = run(ClusterDecisionService(session).get_many(["hash-1", "hash-1", "hash-2"]))

    assert result == {"hash-1": row}
    stmt = session.execute.call_args.args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "cluster_decisions.pair_hash IN" in compiled
    assert len(stmt.compile().params["pair_hash_1"]) == 2


def test_save_many_deduplicates_and_upserts_in_one_statement() -> None:
    empty_session = make_async_session()
    run(ClusterDecisionService(empty_session).save_many([]))
    empty_session.execute.assert_not_called()

    entries: list[ClusterDecisionEntry] = [
        {
            "pair_hash": "hash-1",
            "decision": ClusterDecisionKind.DIFFERENT,
            "confidence": 0.4,
            "model": "m1",
            "prompt_version": "v1",
        },
        {
            "pair_hash": "hash-1",
            "decision": ClusterDecisionKind.SAME,
            "confidence": 0.9,
            "model": "m1",
            "prompt_version": "v1",
        },
        {
            "pair_hash": "hash-2",
            "decision": ClusterDecisionKind.DIFFERENT,
            "confidence": 0.8,
            "model": "m1",
            "prompt_version": "v1",
        },
    ]
    session = make_async_session()

    run(ClusterDecisionService(session).save_many(entries))

    session.execute.assert_awaited_once()
    stmt = session.execute.call_args.args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "INSERT INTO cluster_decisions" in compiled
    assert "ON CONFLICT (pair_hash) DO UPDATE" in compiled
    assert stmt.compile().params["decision_m0"] is ClusterDecisionKind.SAME
