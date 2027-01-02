"""Unit and integration tests for worker job advisory locks."""

import asyncio
import pytest
from hermes_db import advisory_lock
from hermes_worker.jobs.locks import LockName
from tests.integration_utils import make_engine, require_schema


def test_lock_keys_are_stable_and_distinct() -> None:
    keys = [lock.value for lock in LockName]
    assert set(keys) == {824_100_003, 824_100_005, 824_100_006}
    assert len(set(keys)) == len(keys)


def test_unknown_lock_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="maintain-nope"):
        LockName("maintain-nope")  # type: ignore[call-arg]


@pytest.mark.integration
def test_lock_is_exclusive_and_released() -> None:
    async def run() -> None:
        engine = make_engine()
        await require_schema(engine)
        key = LockName.MAINTAIN_EVENTS
        try:
            async with advisory_lock(engine, key) as first:
                assert first is True
                async with advisory_lock(engine, key) as second:
                    assert second is False
            async with advisory_lock(engine, key) as third:
                assert third is True
        finally:
            await engine.dispose()

    asyncio.run(run())
