import logging
from collections.abc import Sequence
from functools import partial

import asyncpg
from pgvector import HalfVector, SparseVector, Vector
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


logger = logging.getLogger(__name__)

_PGVECTOR_CODECS: tuple[
    tuple[str, type[Vector] | type[HalfVector] | type[SparseVector]],
    ...,
] = (
    ("vector", Vector),
    ("halfvec", HalfVector),
    ("sparsevec", SparseVector),
)


def _encode_pgvector(
    vec_cls: type[Vector] | type[HalfVector] | type[SparseVector],
    value: object,
) -> bytes:
    if isinstance(value, vec_cls):
        return value.to_binary()
    if isinstance(value, str):
        return vec_cls.from_text(value).to_binary()
    if isinstance(value, Sequence):
        return vec_cls(list(value)).to_binary()
    return vec_cls(value).to_binary()


async def register_pgvector_codecs(
    conn: asyncpg.Connection,
    schema: str = "public",
) -> None:
    for type_name, vec_cls in _PGVECTOR_CODECS:
        encoder = partial(_encode_pgvector, vec_cls)
        try:
            await conn.set_type_codec(
                type_name,
                schema=schema,
                encoder=encoder,
                decoder=vec_cls.from_binary,
                format="binary",
            )
        except ValueError as exc:
            if str(exc).startswith("unknown type:"):
                logger.debug(
                    "pgvector type %s.%s not found; skipping binary codec.",
                    schema,
                    type_name,
                )
                continue
            raise


def register_pgvector_on_engine(target_engine: AsyncEngine) -> None:
    @event.listens_for(target_engine.sync_engine, "connect")
    def _on_connect(
        dbapi_connection: object,
        _connection_record: object,
    ) -> None:
        run_async = getattr(dbapi_connection, "run_async", None)
        if callable(run_async):
            run_async(register_pgvector_codecs)
