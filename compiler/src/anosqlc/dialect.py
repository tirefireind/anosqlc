"""Database-dialect seam for anosqlc.

Everything the compiler needs that is *database-specific* lives behind a
:class:`Dialect`: how to stand up an ephemeral schema database, how to enumerate
tables and their column types, and how to recover a query's output columns (the
introspection "games"). v1 ships only :class:`Sqlite3Dialect`, but the compiler
threads a ``dialect`` object everywhere so adding Postgres — or sqlite-only
features like ``rowid`` capture — is a matter of another subclass, not a rewrite.

The dialect owns an ephemeral *introspection* connection only. It never touches a
user's real database; generated runtime code does that.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Protocol

from anosqlc.model import Column, SchemaError, affinity_type


class ColumnInfo(Protocol):
    name: str
    decltype: str
    notnull: bool
    pk: bool


class _Col:
    __slots__ = ("name", "decltype", "notnull", "pk")

    def __init__(self, name: str, decltype: str, notnull: bool, pk: bool):
        self.name = name
        self.decltype = decltype
        self.notnull = notnull
        self.pk = pk


class Dialect:
    """Abstract dialect. Subclass per database backend."""

    name: str = "abstract"
    #: DB-API paramstyle the *generated runtime* binds with.
    paramstyle: str = "named"

    def schema_conn(self, migrations: list[str]) -> object:
        """Return an ephemeral connection with ``migrations`` applied, in order."""
        raise NotImplementedError

    def schema_ddl(self, conn: object) -> str:
        """The canonical declarative DDL of the introspected schema.

        The reconcile *target* — the fully-evolved end-state CREATE statements,
        emitted into the generated module as ``SCHEMA`` for ``anosqlc_migrate``.
        """
        raise NotImplementedError

    def tables(self, conn: object) -> list[str]:
        """List user table/view names in schema order."""
        raise NotImplementedError

    def columns(self, conn: object, table: str) -> list[_Col]:
        """Describe the columns of ``table``."""
        raise NotImplementedError

    def primary_key(self, conn: object, table: str) -> list[str]:
        """Primary-key column names of ``table``, in key order ([] if none)."""
        raise NotImplementedError

    def unique_indexes(self, conn: object, table: str) -> list[tuple[str, tuple[str, ...]]]:
        """Unique indexes/constraints of ``table`` other than the primary key,
        as (index_name, column_names) — the targets for upsert-on-unique."""
        raise NotImplementedError

    def autoincrement_pk(self, conn: object, table: str) -> str | None:
        """The primary-key column the DB auto-assigns (so callers omit it on
        insert), or None. Distinct from a *natural* integer key that's supplied."""
        raise NotImplementedError

    def describe(self, conn: object, name: str, sql: str, param_names: list[str]) -> list[str]:
        """Recover the output column *names* of ``sql`` without running it for real.

        ``param_names`` are the query's ``:bind`` parameters; the dialect binds
        them to NULL so the statement prepares. Returns column names in order.
        Preparing the statement against the live schema IS the compile-time schema
        check: a bad column/table raises :class:`SchemaError`.
        """
        raise NotImplementedError

    def py_type(self, col: _Col) -> str:
        """Map a described column to a Python type-annotation string."""
        raise NotImplementedError


class Sqlite3Dialect(Dialect):
    name = "sqlite3"
    paramstyle = "named"

    def schema_conn(self, migrations: list[str]) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        for sql in migrations:
            conn.executescript(sql)
        conn.commit()
        return conn

    def schema_ddl(self, conn: sqlite3.Connection) -> str:
        # Read back the fully-evolved CREATE statements (post-ALTER) from
        # sqlite_master and inject `IF NOT EXISTS` so the result is safe to
        # `executescript` against an already-populated DB — that's exactly what
        # the reconciler does. Tables before views before indexes; rowid keeps
        # creation order (so a table precedes anything that references it).
        rows = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'view' THEN 1 WHEN 'index' THEN 2 ELSE 3 END, rowid"
        ).fetchall()
        return "".join(_if_not_exists(sql) + ";\n" for (sql,) in rows)

    def tables(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
        ).fetchall()
        return [r[0] for r in rows]

    def columns(self, conn: sqlite3.Connection, table: str) -> list[_Col]:
        # PRAGMA table_info: (cid, name, type, notnull, dflt_value, pk)
        out: list[_Col] = []
        for _cid, name, decltype, notnull, _dflt, pk in conn.execute(
            f"PRAGMA table_info({_quote_ident(table)})"
        ).fetchall():
            out.append(_Col(name=name, decltype=decltype or "", notnull=bool(notnull), pk=bool(pk)))
        return out

    def primary_key(self, conn: sqlite3.Connection, table: str) -> list[str]:
        # PRAGMA table_info pk column is the 1-based position in the key (0 = not
        # part of the PK); order by it to recover composite-key order.
        rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
        keyed = sorted(((pk, name) for _cid, name, _t, _nn, _d, pk in rows if pk), key=lambda kv: kv[0])
        return [name for _pos, name in keyed]

    def unique_indexes(self, conn: sqlite3.Connection, table: str) -> list[tuple[str, tuple[str, ...]]]:
        out: list[tuple[str, tuple[str, ...]]] = []
        # PRAGMA index_list: (seq, name, unique, origin, partial). origin 'pk' is
        # the implicit primary-key index (already the default upsert target).
        for _seq, name, unique, origin, partial in conn.execute(f"PRAGMA index_list({_quote_ident(table)})").fetchall():
            if not unique or origin == "pk" or partial:
                continue
            cols = tuple(r[2] for r in conn.execute(f"PRAGMA index_info({_quote_ident(name)})").fetchall())
            if cols:
                out.append((name, cols))
        return out

    def autoincrement_pk(self, conn: sqlite3.Connection, table: str) -> str | None:
        # Only an `INTEGER PRIMARY KEY AUTOINCREMENT` is auto-assigned; a plain
        # `INTEGER PRIMARY KEY` (a natural key like a PR number) must be supplied.
        # AUTOINCREMENT isn't in PRAGMA table_info, so read it off the DDL.
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        if row and row[0] and "AUTOINCREMENT" in row[0].upper():
            pk = self.primary_key(conn, table)
            return pk[0] if len(pk) == 1 else None
        return None

    def describe(self, conn: sqlite3.Connection, name: str, sql: str, param_names: list[str]) -> list[str]:
        # The "games": wrap the body as a zero-row subquery so we get a full
        # cursor.description without fetching, and bind every :param to NULL so
        # the statement prepares regardless of what real values would be.
        body = sql.rstrip().rstrip(";")
        wrapped = f"SELECT * FROM (\n{body}\n) WHERE 0"
        params = dict.fromkeys(param_names)
        try:
            cur = conn.execute(wrapped, params)
        except sqlite3.OperationalError as e:
            # Preparing against the real schema failed — the compile-time check.
            raise SchemaError(f"query '{name}' does not compile against the schema: {e}") from e
        try:
            return [d[0] for d in (cur.description or [])]
        finally:
            cur.close()

    def py_type(self, col: _Col) -> str:
        # A PRIMARY KEY column is never NULL even if NOT NULL was omitted.
        nullable = not col.notnull and not col.pk
        return affinity_type(col.decltype, nullable=nullable)

    def column_for(self, col: _Col) -> Column:
        return Column(name=col.name, type=self.py_type(col))


def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


_CREATE_OBJ = re.compile(
    r"^(\s*CREATE\s+(?:(?:UNIQUE|TEMP|TEMPORARY|VIRTUAL)\s+)*(?:TABLE|INDEX|VIEW|TRIGGER)\s+)",
    re.IGNORECASE,
)


def _if_not_exists(sql: str) -> str:
    """Insert ``IF NOT EXISTS`` after the ``CREATE <object>`` keyword if absent."""
    if re.search(r"\bIF\s+NOT\s+EXISTS\b", sql, re.IGNORECASE):
        return sql
    m = _CREATE_OBJ.match(sql)
    if not m:
        return sql
    return sql[: m.end()] + "IF NOT EXISTS " + sql[m.end() :]


_DIALECTS: dict[str, type[Dialect]] = {"sqlite3": Sqlite3Dialect}


def get_dialect(name: str) -> Dialect:
    try:
        return _DIALECTS[name]()
    except KeyError:
        raise ValueError(f"unknown dialect: {name!r} (have {sorted(_DIALECTS)})")
