---
trigger: always_on
description: Strict workspace development standards for AI agents, including database query and SQL expression boundaries.
---

# Development Standards

## Database & SQL Expression Boundary (Strict)

- **No SQL or DB Expressions Outside `hermes-db`**: Strictly do **not** construct, use, or execute SQL or SQLAlchemy database expressions in any `apps/*` or `libs/*` package **except `libs/shared/hermes-db` (`hermes-db`)**.
  - **Forbidden outside `libs/shared/hermes-db`**:
    - Query and DML builders: `select`, `insert`, `update`, `delete`, `values`, `text`, `literal`, `column`, `func`, `case`, `and_`, `or_`, `aliased`, `lateral`, GeoAlchemy2/pgvector operators, or raw SQL strings.
    - Execution calls: `session.execute(...)`, `session.scalar(...)`, `session.scalars(...)`, `connection.execute(...)`, or `session.get(...)`.
- **Where Queries Must Live**: All SQL/ORM expressions, query builders, bulk writes, and `session.execute` calls must live exclusively inside `libs/shared/hermes-db/src/hermes_db/queries/` or `libs/shared/hermes-db/src/hermes_db/services/`.
- **Allowed Session Usage in Consumers**: Consumer apps (`apps/hermes-api`, `apps/hermes-worker`, etc.) and other libraries may only inject/open `AsyncSession`, manage transaction boundaries (`commit()`, `rollback()`), and call typed query functions or service methods imported from `hermes_db`.
- **No Copycatting Legacy Inline Queries**: If existing code outside `hermes-db` contains inline SQLAlchemy expressions or `session.execute(...)` calls, never replicate that pattern or add new inline DB expressions alongside it—place new or modified persistence logic in `libs/shared/hermes-db` instead.
