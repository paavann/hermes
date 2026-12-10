"""Tests for the local database schema reset service."""

import asyncio
from unittest.mock import AsyncMock

from hermes_db.services.reset import RESET_STATEMENTS, reset_local_schema


def test_reset_executes_statements_in_order_and_commits() -> None:
    session = AsyncMock()

    asyncio.run(reset_local_schema(session))

    statements = [str(call.args[0]) for call in session.execute.call_args_list]
    assert statements == list(RESET_STATEMENTS)
    session.commit.assert_awaited_once()
