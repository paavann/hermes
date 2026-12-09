import enum
from typing import Final


class LockName(enum.StrEnum):
    INGEST_ARTICLES = "ingest-articles"
    BUILD_EVENTS = "build-events"
    MAINTAIN_EVENTS = "maintain-events"
    HEALTHCHECK = "healthcheck"


# stable 64-bit keys. each command has its own lock so a short maintenance run
# cannot block a diagnostic probe, while repeated runs of one command still skip.
LOCK_KEYS: Final[dict[LockName, int]] = {
    LockName.INGEST_ARTICLES: 824_100_005,
    LockName.BUILD_EVENTS: 824_100_006,
    LockName.MAINTAIN_EVENTS: 824_100_003,
    LockName.HEALTHCHECK: 824_100_004,
}


def lock_key(name: LockName) -> int:
    try:
        return LOCK_KEYS[name]
    except KeyError as exc:
        raise ValueError(f"unknown job lock '{name}'.") from exc
