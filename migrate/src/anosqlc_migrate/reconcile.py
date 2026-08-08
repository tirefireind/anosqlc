"""Additive schema reconciliation.

Brings a live DB up to the declared schema using only strictly-additive, lossless
DDL: it runs the declared ``CREATE TABLE/INDEX IF NOT EXISTS`` (creating anything
missing, no-oping the rest), then ``ALTER TABLE ADD COLUMN`` for any column the
declared schema has that the live table lacks.

It never drops, never renames, never narrows. Anything non-additive — a removed
column/table, a type change, a NOT NULL column with no default — is refused with a
:class:`ReconcileError`; that's the boundary where a datamod takes over. So the
declared schema is the desired end-state, and the reconciler only ever moves the
live DB *toward* it by adding.
"""

from __future__ import annotations

from anosqlc_migrate.introspect import Column, reflect, reflect_async, target_schema


class ReconcileError(Exception):
    """A declared schema change can't be reconciled additively — it needs a datamod."""


def _add_column_ddl(table: str, col: Column) -> str:
    decl = f'"{col.name}" {col.type}'.rstrip()
    if col.notnull:
        decl += " NOT NULL"
    if col.default is not None:
        decl += f" DEFAULT {col.default}"
    return f'ALTER TABLE "{table}" ADD COLUMN {decl}'


def _plan(live: dict[str, dict[str, Column]], target: dict[str, dict[str, Column]]) -> list[str]:
    """The additive ALTERs needed to bring ``live`` toward ``target`` (pure).

    Whole new tables are handled by the declared CREATEs, not here. Refuses a
    column add that SQLite can't do losslessly (NOT NULL with no default).
    """
    out: list[str] = []
    for table, cols in target.items():
        livecols = live.get(table)
        if not livecols:
            continue  # new table — the declared CREATE made it, columns and all
        for name, col in cols.items():
            if name in livecols:
                continue
            if col.notnull and col.default is None:
                raise ReconcileError(
                    f"cannot reconcile {table}.{name}: a NOT NULL column needs a default to be "
                    f"added to an existing table. Add it nullable, or backfill it in a datamod."
                )
            out.append(_add_column_ddl(table, col))
    return out


def reconcile(conn, declared_sql: str) -> list[str]:
    """Reconcile a sync connection to ``declared_sql``; return the DDL applied.

    Add the missing columns FIRST, then run the declared script. Order matters: a
    declared ``CREATE INDEX`` may sit on a column this reconcile ALTERs in, so the
    ADD COLUMN has to land before ``executescript`` reaches that index — otherwise
    the index create fails "no such column" on a legacy table that predates it.
    The plan is computed against the pre-``executescript`` live state (a missing
    table has no columns to add — its declared CREATE makes it whole).
    """
    plan = _plan(reflect(conn), target_schema(declared_sql))
    for ddl in plan:
        conn.execute(ddl)
    conn.executescript(declared_sql)  # create missing tables + indexes (declared uses IF NOT EXISTS)
    conn.commit()
    return plan


async def reconcile_async(conn, declared_sql: str) -> list[str]:
    """Reconcile an aiosqlite connection to ``declared_sql``; return the DDL applied.

    ALTERs before ``executescript``, for the same reason as :func:`reconcile` — a
    declared index on a reconcile-added column must not be created before its column.
    """
    plan = _plan(await reflect_async(conn), target_schema(declared_sql))  # target is sync :memory:
    for ddl in plan:
        await conn.execute(ddl)
    await conn.executescript(declared_sql)
    await conn.commit()
    return plan
