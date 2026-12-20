from __future__ import annotations

import uuid
import hashlib
from datetime import datetime
from collections.abc import Iterable, Sequence


def _digest(*parts: str) -> str:
    payload = "|".join(parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ordered_pair[T](
    left_id: uuid.UUID,
    left_value: T,
    right_id: uuid.UUID,
    right_value: T,
) -> tuple[tuple[uuid.UUID, T], tuple[uuid.UUID, T]]:
    if left_id <= right_id:
        return (left_id, left_value), (right_id, right_value)
    return (right_id, right_value), (left_id, left_value)


def cluster_pair_hash(
    article_id: uuid.UUID,
    candidate_event_id: uuid.UUID,
    candidate_member_hash: str | None,
    prompt_version: str,
) -> str:
    return _digest(
        "cluster",
        str(article_id),
        str(candidate_event_id),
        candidate_member_hash or "none",
        prompt_version,
    )


def merge_pair_hash(
    left_id: uuid.UUID,
    left_member_hash: str | None,
    right_id: uuid.UUID,
    right_member_hash: str | None,
    prompt_version: str,
) -> str:
    (first_id, first_hash), (second_id, second_hash) = _ordered_pair(
        left_id,
        left_member_hash,
        right_id,
        right_member_hash,
    )
    return _digest(
        "merge",
        str(first_id),
        str(second_id),
        first_hash or "none",
        second_hash or "none",
        prompt_version,
    )


def thread_pair_hash(
    event_id: uuid.UUID,
    thread_id: uuid.UUID,
    last_event_at: datetime | None,
    prompt_version: str,
) -> str:
    return _digest(
        "thread",
        str(event_id),
        str(thread_id),
        last_event_at.isoformat() if last_event_at is not None else "none",
        prompt_version,
    )


def consolidate_thread_hash(
    thread_id: uuid.UUID,
    event_versions: Sequence[tuple[uuid.UUID, str | None]],
    prompt_version: str,
) -> str:
    return _digest(
        "consolidate",
        str(thread_id),
        *(
            f"{event_id}:{member_hash or 'none'}"
            for event_id, member_hash in event_versions
        ),
        prompt_version,
    )


def relationship_version_key(
    member_hash: str | None,
    version: int,
    actor_keys: Iterable[str] = (),
) -> str:
    base = member_hash or f"v{version}"
    keys = sorted(actor_keys)
    if not keys:
        return base
    return f"{base}|actors={','.join(keys)}"


def relationship_pair_hash(
    left_id: uuid.UUID,
    left_version_key: str,
    right_id: uuid.UUID,
    right_version_key: str,
    prompt_version: str,
) -> str:
    (first_id, first_key), (second_id, second_key) = _ordered_pair(
        left_id,
        left_version_key,
        right_id,
        right_version_key,
    )
    return _digest(
        "rel",
        str(first_id),
        str(second_id),
        first_key,
        second_key,
        prompt_version,
    )
