from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from sqlalchemy import String, column, select, table, text
from sqlalchemy.ext.asyncio import AsyncSession


_INFORMATION_SCHEMA_COLUMNS = table(
    "columns",
    column("table_schema", String),
    column("table_name", String),
    column("column_name", String),
    schema="information_schema",
)

_SCHEMA_METADATA_SQL = text(
    """
    SELECT
        (
            SELECT pg_get_constraintdef(c.oid)
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = :schema
              AND t.relname = 'articles'
              AND c.conname = 'ingeststatus'
        ) AS ingest_constraint,
        to_regclass(
            format('%I.%I', CAST(:schema AS text), 'idx_articles_analyzing_claimed_at')
        ) IS NOT NULL AS claim_index_exists,
        to_regclass(
            format('%I.%I', CAST(:schema AS text), 'uq_articles_canonical_url_hash')
        ) IS NOT NULL AS url_identity_index_exists
    """
)


@dataclass(frozen=True, slots=True)
class SchemaSnapshot:
    columns: Mapping[str, frozenset[str]]
    ingest_constraint: str | None
    claim_index_exists: bool
    url_identity_index_exists: bool


async def probe_schema(
    session: AsyncSession,
    tables: Collection[str],
    schema: str = "public",
) -> SchemaSnapshot:
    """Load schema columns and constraint/index checks in up to two queries."""
    grouped: dict[str, set[str]] = defaultdict(set)
    if tables:
        columns_stmt = select(
            _INFORMATION_SCHEMA_COLUMNS.c.table_name,
            _INFORMATION_SCHEMA_COLUMNS.c.column_name,
        ).where(
            _INFORMATION_SCHEMA_COLUMNS.c.table_schema == schema,
            _INFORMATION_SCHEMA_COLUMNS.c.table_name.in_(tables),
        )
        rows = (await session.execute(columns_stmt)).all()
        for table_name, column_name in rows:
            grouped[table_name].add(column_name)

    row = (await session.execute(_SCHEMA_METADATA_SQL, {"schema": schema})).one()
    return SchemaSnapshot(
        columns=MappingProxyType({t: frozenset(cols) for t, cols in grouped.items()}),
        ingest_constraint=row.ingest_constraint,
        claim_index_exists=bool(row.claim_index_exists),
        url_identity_index_exists=bool(row.url_identity_index_exists),
    )