from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import cast, literal, values
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Values


def typed_values(
    name: str,
    columns: Sequence[ColumnElement[object] | InstrumentedAttribute[object]],
    rows: Sequence[Sequence[object]],
) -> Values:
    """Build a values CTE whose cells retain explicit SQL types for NULLs."""
    return values(*columns, name=name).data(
        [
            tuple(
                cast(literal(value, col.type), col.type)
                for value, col in zip(row, columns, strict=True)
            )
            for row in rows
        ]
    )
