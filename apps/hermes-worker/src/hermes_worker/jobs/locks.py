import enum


class LockName(enum.IntEnum):
    """Stable 64-bit advisory lock keys, one per mutating command."""

    INGEST_ARTICLES = 824_100_005
    BUILD_EVENTS = 824_100_006
    MAINTAIN_EVENTS = 824_100_003
