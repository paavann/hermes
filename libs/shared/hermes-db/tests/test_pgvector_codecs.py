"""Tests for hermes_db.pgvector_codecs."""

from unittest.mock import AsyncMock, MagicMock

from conftest import run
from pgvector import HalfVector, SparseVector, Vector
from sqlalchemy.ext.asyncio import create_async_engine

from hermes_db.pgvector_codecs import (
    _encode_pgvector,
    register_pgvector_codecs,
    register_pgvector_on_engine,
)


class TestPgvectorCodecs:
    def test_encode_pgvector_handles_text_sequence_and_native_types(self):
        half_from_text = _encode_pgvector(HalfVector, "[0.25,-0.5]")
        half_from_seq = _encode_pgvector(HalfVector, (0.25, -0.5))
        half_from_obj = _encode_pgvector(HalfVector, HalfVector([0.25, -0.5]))
        assert half_from_text == half_from_seq == half_from_obj
        assert HalfVector.from_binary(half_from_text).to_list() == [0.25, -0.5]

        vec_bytes = _encode_pgvector(Vector, "[1.0,2.0]")
        assert Vector.from_binary(vec_bytes).to_list() == [1.0, 2.0]

        sparse_bytes = _encode_pgvector(SparseVector, "{1:0.5}/3")
        assert SparseVector.from_binary(sparse_bytes).to_list() == [0.5, 0.0, 0.0]

    def test_register_pgvector_codecs_registers_all_three_types(self):
        conn = MagicMock()
        conn.set_type_codec = AsyncMock()

        run(register_pgvector_codecs(conn))

        registered = [call.args[0] for call in conn.set_type_codec.await_args_list]
        assert registered == ["vector", "halfvec", "sparsevec"]
        for call in conn.set_type_codec.await_args_list:
            assert call.kwargs["format"] == "binary"
            assert call.kwargs["schema"] == "public"

    def test_register_pgvector_codecs_skips_missing_extension_types(self):
        conn = MagicMock()
        conn.set_type_codec = AsyncMock(
            side_effect=ValueError("unknown type: public.vector")
        )

        run(register_pgvector_codecs(conn))

        assert conn.set_type_codec.await_count == 3

    def test_register_pgvector_on_engine_hooks_connect_event(self):
        eng = create_async_engine(
            "postgresql+asyncpg://user:pass@localhost:5432/hermes"
        )
        try:
            before = len(eng.sync_engine.pool.dispatch.connect.listeners)
            register_pgvector_on_engine(eng)
            listeners = eng.sync_engine.pool.dispatch.connect.listeners
            assert len(listeners) == before + 1

            dbapi_conn = MagicMock()
            listeners[-1](dbapi_conn, MagicMock())
            dbapi_conn.run_async.assert_called_once_with(register_pgvector_codecs)
        finally:
            run(eng.dispose())
