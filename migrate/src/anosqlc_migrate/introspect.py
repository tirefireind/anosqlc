"""Live SQLite schema reflection for the reconciler.

Dependency-free (PRAGMA only) so the runtime stays stdlib + aiosqlite. Reflects a
connection (or a declared-schema string, via a throwaway ``:memory:`` DB) into a
plain ``{table: {column: Column}}`` map the reconciler diffs.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple


class Column(NamedTuple):
    name: str
    type: str  # the declared type text, verbatim
    notnull: bool
    default: str | None  # the DEFAULT clause's SQL literal, or None


# The datamod ledger is bookkeeping, not user schema — never reconcile against it.
_LEDGER = "anosqlc_datamod"
_TABLES_SQL = (
    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name <> ? ORDER BY rowid"
)


def _columns(rows: list[tuple]) -> dict[str, Column]:
    # PRAGMA table_info rows: (cid, name, type, notnull, dflt_value, pk)
    return {name: Column(name, typ or "", bool(notnull), dflt) for _cid, name, typ, notnull, dflt, _pk in rows}


def reflect(conn: sqlite3.Connection) -> dict[str, dict[str, Column]]:
    """Reflect a sync connection's user tables → {table: {column: Column}}."""
    tables = [r[0] for r in conn.execute(_TABLES_SQL, (_LEDGER,)).fetchall()]
    return {t: _columns(conn.execute(f'PRAGMA table_info("{t}")').fetchall()) for t in tables}


async def reflect_async(conn) -> dict[str, dict[str, Column]]:
    """Reflect an aiosqlite connection's user tables."""
    tables = [r[0] for r in await (await conn.execute(_TABLES_SQL, (_LEDGER,))).fetchall()]
    out: dict[str, dict[str, Column]] = {}
    for t in tables:
        out[t] = _columns(await (await conn.execute(f'PRAGMA table_info("{t}")')).fetchall())
    return out


def target_schema(declared_sql: str) -> dict[str, dict[str, Column]]:
    """The schema the declared DDL *describes*, via a throwaway ``:memory:`` DB.

    Always sync — it's pure computation off the DDL text, independent of the live
    (possibly async) connection.
    """
    mem = sqlite3.connect(":memory:")
    try:
        mem.executescript(declared_sql)
        return reflect(mem)
    finally:
        mem.close()
