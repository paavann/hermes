"""Unit tests for stable adjudication decision hashes."""

import uuid
from datetime import UTC, datetime
from hermes_worker.services.pair_hashes import (
    cluster_pair_hash,
    consolidate_thread_hash,
    merge_pair_hash,
    relationship_pair_hash,
    relationship_version_key,
    thread_pair_hash,
)


EVENT_A = uuid.UUID("00000000-0000-0000-0000-000000000001")
EVENT_B = uuid.UUID("00000000-0000-0000-0000-000000000002")
THREAD_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
ARTICLE_ID = uuid.UUID("00000000-0000-0000-0000-000000000004")
TIMESTAMP = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class TestPayloadStability:
    def test_cluster_pair_hash(self) -> None:
        digest = cluster_pair_hash(ARTICLE_ID, EVENT_A, "hash-a", "cluster-v1")

        assert (
            digest == "71b31d7b6fdb61d24666c905dab861b13be8d21ae960c33f0c103b97781c2dd8"
        )

    def test_cluster_pair_hash_uses_none_for_missing_member_hash(self) -> None:
        digest = cluster_pair_hash(ARTICLE_ID, EVENT_A, None, "cluster-v1")

        assert (
            digest == "9125f3a854d996a1ef14c31b848445cbb41b1927a608a3f5e08f25e56eb98032"
        )

    def test_merge_pair_hash_orders_events_by_id(self) -> None:
        forward = merge_pair_hash(
            EVENT_A,
            "hash-a",
            EVENT_B,
            "hash-b",
            "merge-v1",
        )
        reversed_order = merge_pair_hash(
            EVENT_B,
            "hash-b",
            EVENT_A,
            "hash-a",
            "merge-v1",
        )

        assert forward == reversed_order
        assert (
            forward
            == "4e7a2d7586c015b85bb6e572802302e4a5338eac9297a56c01d4845c97b40442"
        )

    def test_merge_pair_hash_uses_none_for_missing_member_hash(self) -> None:
        digest = merge_pair_hash(EVENT_A, None, EVENT_B, "hash-b", "merge-v1")

        assert (
            digest == "25efbcd5535766e8f4278d59978dcf31fa67c2d08821922bdbe12d0c1019270a"
        )

    def test_thread_pair_hash_with_last_event_at(self) -> None:
        digest = thread_pair_hash(EVENT_A, THREAD_ID, TIMESTAMP, "thread-v1")

        assert (
            digest == "e2e334bd465afa2e057956cfe3c03c0ea817e86d0dcd088cf7be9d8830e4b2dd"
        )

    def test_thread_pair_hash_without_last_event_at(self) -> None:
        digest = thread_pair_hash(EVENT_A, THREAD_ID, None, "thread-v1")

        assert (
            digest == "2493de094fd2d12e23e01269a21945c196cc45044947c39f182582798bda132d"
        )

    def test_consolidate_thread_hash_preserves_event_order(self) -> None:
        digest = consolidate_thread_hash(
            THREAD_ID,
            [(EVENT_B, "hash-b"), (EVENT_A, None)],
            "consolidate-v1",
        )
        reordered = consolidate_thread_hash(
            THREAD_ID,
            [(EVENT_A, None), (EVENT_B, "hash-b")],
            "consolidate-v1",
        )

        assert (
            digest == "8abd87a196f8de3214ade75cbbe9153923052c4d0e314086e8c09cc476c5ab55"
        )
        assert reordered != digest

    def test_relationship_pair_hash(self) -> None:
        digest = relationship_pair_hash(
            EVENT_A,
            "hash-a",
            EVENT_B,
            "hash-b",
            "relation-v1",
        )

        assert (
            digest == "bb27b0a5f8bebfa41947bf2caba7d44d1a7c5b6b71930bbf9e5e11c867d90cde"
        )

    def test_relationship_version_key_prefers_member_hash(self) -> None:
        assert relationship_version_key("hash-a", 4) == "hash-a"
        assert relationship_version_key("hash-a", 4) == relationship_version_key(
            "hash-a", 9
        )

    def test_relationship_version_key_falls_back_to_version(self) -> None:
        assert relationship_version_key(None, 4) == "v4"

    def test_relationship_version_key_sorts_actor_keys(self) -> None:
        key = relationship_version_key(
            "hash-a",
            4,
            frozenset({"bob", "alice"}),
        )

        assert key == "hash-a|actors=alice,bob"

    def test_relationship_pair_hash_with_actor_keys(self) -> None:
        left_key = relationship_version_key(
            "hash-a",
            1,
            frozenset({"bob", "alice"}),
        )
        right_key = relationship_version_key(None, 2)
        digest = relationship_pair_hash(
            EVENT_A,
            left_key,
            EVENT_B,
            right_key,
            "relation-v1",
        )

        assert (
            digest == "704fa24409699798f0b606e376c199d5296675891f50cad897f66f4e4bfd7576"
        )


class TestVersioning:
    def test_prompt_version_changes_every_domain_key(self) -> None:
        events = [(EVENT_A, "hash-a"), (EVENT_B, "hash-b")]

        assert cluster_pair_hash(
            ARTICLE_ID, EVENT_A, "hash-a", "v1"
        ) != cluster_pair_hash(ARTICLE_ID, EVENT_A, "hash-a", "v2")
        assert merge_pair_hash(
            EVENT_A, "hash-a", EVENT_B, "hash-b", "v1"
        ) != merge_pair_hash(EVENT_A, "hash-a", EVENT_B, "hash-b", "v2")
        assert thread_pair_hash(
            EVENT_A, THREAD_ID, TIMESTAMP, "v1"
        ) != thread_pair_hash(EVENT_A, THREAD_ID, TIMESTAMP, "v2")
        assert consolidate_thread_hash(
            THREAD_ID, events, "v1"
        ) != consolidate_thread_hash(THREAD_ID, events, "v2")
        assert relationship_pair_hash(
            EVENT_A, "hash-a", EVENT_B, "hash-b", "v1"
        ) != relationship_pair_hash(EVENT_A, "hash-a", EVENT_B, "hash-b", "v2")

    def test_member_state_changes_domain_keys(self) -> None:
        assert cluster_pair_hash(
            ARTICLE_ID, EVENT_A, "hash-a", "v1"
        ) != cluster_pair_hash(ARTICLE_ID, EVENT_A, "hash-b", "v1")
        assert merge_pair_hash(
            EVENT_A, "hash-a", EVENT_B, "hash-b", "v1"
        ) != merge_pair_hash(EVENT_A, "hash-changed", EVENT_B, "hash-b", "v1")
        assert thread_pair_hash(
            EVENT_A, THREAD_ID, TIMESTAMP, "v1"
        ) != thread_pair_hash(EVENT_A, THREAD_ID, None, "v1")
        assert consolidate_thread_hash(
            THREAD_ID, [(EVENT_A, "hash-a")], "v1"
        ) != consolidate_thread_hash(THREAD_ID, [(EVENT_A, "hash-b")], "v1")
        assert relationship_pair_hash(
            EVENT_A,
            relationship_version_key(None, 1),
            EVENT_B,
            "hash-b",
            "v1",
        ) != relationship_pair_hash(
            EVENT_A,
            relationship_version_key(None, 2),
            EVENT_B,
            "hash-b",
            "v1",
        )


class TestDomainIsolation:
    def test_domains_do_not_collide_for_identical_identifiers(self) -> None:
        prompt_version = "v1"
        digests = {
            cluster_pair_hash(ARTICLE_ID, EVENT_A, "hash-a", prompt_version),
            merge_pair_hash(EVENT_A, "hash-a", EVENT_B, "hash-b", prompt_version),
            thread_pair_hash(EVENT_A, THREAD_ID, TIMESTAMP, prompt_version),
            consolidate_thread_hash(
                THREAD_ID,
                [(EVENT_A, "hash-a"), (EVENT_B, "hash-b")],
                prompt_version,
            ),
            relationship_pair_hash(
                EVENT_A, "hash-a", EVENT_B, "hash-b", prompt_version
            ),
        }

        assert len(digests) == 5
