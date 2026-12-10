"""Tests for hermes_db.session — get_db, init_db, close_db.

All tests fully mock the SQLAlchemy async engine so no real database is
required.  The engine-level module globals (``engine``,
``AsyncSessionLocal``) are patched via ``unittest.mock.patch``.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import run


# ---------------------------------------------------------------------------
# get_db — async generator that yields a session
# ---------------------------------------------------------------------------


class TestGetDb:
    def test_yields_session_on_happy_path(self):
        """get_db must yield the session created by AsyncSessionLocal."""
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        mock_session_factory = MagicMock(return_value=mock_session)

        with patch("hermes_db.session.AsyncSessionLocal", mock_session_factory):
            from hermes_db.session import get_db

            async def _consume():
                async for s in get_db():
                    return s

            result = run(_consume())
        assert result is mock_session

    def test_rolls_back_on_exception(self):
        """If the caller raises inside get_db, session.rollback must be called."""
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.rollback = AsyncMock()

        mock_session_factory = MagicMock(return_value=mock_session)

        with patch("hermes_db.session.AsyncSessionLocal", mock_session_factory):
            from hermes_db.session import get_db

            async def _raise():
                async for _s in get_db():
                    raise RuntimeError("simulated error")

            with pytest.raises(RuntimeError, match="simulated error"):
                run(_raise())

        mock_session.rollback.assert_awaited_once()

    def test_exception_is_re_raised(self):
        """After rollback, the original exception must propagate to the caller."""
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.rollback = AsyncMock()

        with patch(
            "hermes_db.session.AsyncSessionLocal", MagicMock(return_value=mock_session)
        ):
            from hermes_db.session import get_db

            class _CustomError(Exception):
                pass

            async def _raise():
                async for _s in get_db():
                    raise _CustomError("boom")

            with pytest.raises(_CustomError, match="boom"):
                run(_raise())


# ---------------------------------------------------------------------------
# init_db
# ---------------------------------------------------------------------------


class TestInitDb:
    def _make_engine_mock(self, *, conn_raises: Exception | None = None) -> MagicMock:
        """Build a fake engine with a controllable begin() context manager."""
        conn = AsyncMock()
        conn.execute = AsyncMock(side_effect=conn_raises)

        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=conn)
        cm.__aexit__ = AsyncMock(return_value=False)

        engine = MagicMock()
        engine.begin = MagicMock(return_value=cm)
        return engine

    def test_logs_success_on_connection(self, caplog):
        """A successful connection must emit an INFO log."""
        engine = self._make_engine_mock()
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_factory = MagicMock(return_value=mock_session)

        with (
            patch("hermes_db.session.engine", engine),
            patch("hermes_db.session.AsyncSessionLocal", mock_factory),
            caplog.at_level(logging.INFO, logger="hermes_db.session"),
        ):
            from hermes_db.session import init_db

            run(init_db())

        assert any("successfully connected" in r.message for r in caplog.records)

    def test_raises_and_logs_error_on_connection_failure(self, caplog):
        """A DB connection failure must re-raise and emit an ERROR log."""
        engine = self._make_engine_mock(conn_raises=OSError("refused"))

        with (
            patch("hermes_db.session.engine", engine),
            caplog.at_level(logging.ERROR, logger="hermes_db.session"),
        ):
            from hermes_db.session import init_db

            with pytest.raises(OSError, match="refused"):
                run(init_db())

        assert any("failed to connect" in r.message for r in caplog.records)

    def test_reconfigures_engine_when_db_url_provided(self):
        """When db_url is passed, a new engine must be created and AsyncSessionLocal reconfigured."""
        old_engine = self._make_engine_mock()
        old_engine.dispose = AsyncMock()

        new_engine = self._make_engine_mock()
        new_engine.dispose = AsyncMock()

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_factory = MagicMock(return_value=mock_session)
        mock_factory.configure = MagicMock()

        with (
            patch("hermes_db.session.engine", old_engine),
            patch(
                "hermes_db.session.create_async_engine", return_value=new_engine
            ) as mock_create,
            patch("hermes_db.session.register_pgvector_on_engine") as mock_register,
            patch("hermes_db.session.AsyncSessionLocal", mock_factory),
        ):
            from hermes_db.session import init_db

            custom_url = "postgresql+asyncpg://user:pass@dbhost:5432/custom_db"
            run(init_db(db_url=custom_url))

            old_engine.dispose.assert_awaited_once()
            mock_create.assert_called_once_with(
                custom_url,
                echo=False,
                pool_size=5,
                pool_pre_ping=True,
                max_overflow=10,
                connect_args={"statement_cache_size": 0},
            )
            mock_register.assert_called_once_with(new_engine)
            mock_factory.configure.assert_called_once_with(bind=new_engine)

    def test_accepts_custom_pool_sizing(self):
        new_engine = self._make_engine_mock()
        new_engine.dispose = AsyncMock()
        mock_factory = MagicMock()
        mock_factory.configure = MagicMock()

        with (
            patch("hermes_db.session.engine", None),
            patch(
                "hermes_db.session.create_async_engine", return_value=new_engine
            ) as mock_create,
            patch("hermes_db.session.register_pgvector_on_engine"),
            patch("hermes_db.session.AsyncSessionLocal", mock_factory),
        ):
            from hermes_db.session import init_db

            custom_url = "postgresql+asyncpg://user:pass@dbhost:5432/custom_db"
            run(init_db(db_url=custom_url, pool_size=2, max_overflow=3))

            mock_create.assert_called_once_with(
                custom_url,
                echo=False,
                pool_size=2,
                pool_pre_ping=True,
                max_overflow=3,
                connect_args={"statement_cache_size": 0},
            )

    def test_raises_value_error_when_no_url_and_uninitialized_engine(self):
        """When db_url is None and engine is None, ValueError must be raised."""
        with patch("hermes_db.session.engine", None):
            from hermes_db.session import init_db

            with pytest.raises(
                ValueError,
                match="db url must be provided when database engine is not initialized",
            ):
                run(init_db())


# ---------------------------------------------------------------------------
# close_db
# ---------------------------------------------------------------------------


class TestCloseDb:
    def test_disposes_engine(self):
        """close_db must call engine.dispose() to release connection pool."""
        mock_engine = AsyncMock()
        mock_engine.dispose = AsyncMock()

        with patch("hermes_db.session.engine", mock_engine):
            from hermes_db.session import close_db

            run(close_db())

        mock_engine.dispose.assert_awaited_once()

    def test_logs_closure_message(self, caplog):
        """After disposing, an INFO log must be emitted."""
        mock_engine = AsyncMock()
        mock_engine.dispose = AsyncMock()

        with (
            patch("hermes_db.session.engine", mock_engine),
            caplog.at_level(logging.INFO, logger="hermes_db.session"),
        ):
            from hermes_db.session import close_db

            run(close_db())

        assert any("closed" in r.message for r in caplog.records)
