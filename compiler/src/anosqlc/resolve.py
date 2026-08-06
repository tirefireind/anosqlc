"""Resolve raw parsed queries into a fully-typed :class:`anosqlc.model.Module`.

This is where the schema comes alive: the migration scripts are applied to an
ephemeral dialect database, the tables are introspected into shared structs, and
each query's output columns/types and parameter types are resolved against that
schema. ``SELECT *`` (and any projection whose columns exactly match a table) is
aliased back to the shared table struct — the orm-lite win.
"""

from __future__ import annotations

import re

from anosqlc.crud import crud_queries
from anosqlc.dialect import Dialect
from anosqlc.model import Column, Module, Op, Param, Query, RowType, Table, pascal
from anosqlc.parse import RawQuery

_INSERT_INTO = re.compile(r"insert\s+(?:or\s+\w+\s+)?into\s+(\"[^\"]+\"|`[^`]+`|\w+)", re.IGNORECASE)
_UPDATE = re.compile(r"update\s+(?:or\s+\w+\s+)?(\"[^\"]+\"|`[^`]+`|\w+)", re.IGNORECASE)
_DELETE_FROM = re.compile(r"delete\s+from\s+(\"[^\"]+\"|`[^`]+`|\w+)", re.IGNORECASE)
_RETURNING = re.compile(r"\breturning\b\s+(.*?)\s*;?\s*$", re.IGNORECASE | re.DOTALL)


def _is_migration(q: RawQuery) -> bool:
    return q.op is Op.SCRIPT and q.name.startswith("migration")


def _unquote(ident: str) -> str:
    if ident and ident[0] in '"`':
        return ident[1:-1]
    return ident


class _Schema:
    """Introspected schema: table structs + a column-name → type lookup."""

    def __init__(self, dialect: Dialect, conn: object):
        self._dialect = dialect
        self._conn = conn
        self.tables: list[Table] = []
        #: table class name -> ordered tuple of column names, for reuse matching.
        self._by_columns: dict[tuple[str, ...], str] = {}
        #: bare column name -> type, or None when the name is ambiguous across tables.
        self._col_types: dict[str, str | None] = {}
        #: sql table name -> Table
        self._tables_by_sql: dict[str, Table] = {}
        self._build()

    def _build(self) -> None:
        for sql_name in self._dialect.tables(self._conn):
            cols = [self._dialect.column_for(c) for c in self._dialect.columns(self._conn, sql_name)]
            pk = tuple(self._dialect.primary_key(self._conn, sql_name))
            uniq = tuple(self._dialect.unique_indexes(self._conn, sql_name))
            auto = self._dialect.autoincrement_pk(self._conn, sql_name)
            table = Table(
                name=pascal(sql_name),
                table=sql_name,
                columns=tuple(cols),
                pk=pk,
                unique_indexes=uniq,
                autoincrement=auto,
            )
            self.tables.append(table)
            self._tables_by_sql[sql_name] = table
            self._by_columns[tuple(c.name for c in cols)] = table.name
            for c in cols:
                if c.name not in self._col_types:
                    self._col_types[c.name] = c.type
                elif self._col_types[c.name] != c.type:
                    self._col_types[c.name] = None  # ambiguous

    def type_of(self, column_name: str) -> str:
        t = self._col_types.get(column_name)
        return t if t else "Any"

    def reuse(self, column_names: tuple[str, ...]) -> str | None:
        return self._by_columns.get(column_names)

    def table_by_sql(self, name: str) -> Table | None:
        return self._tables_by_sql.get(name)

    def describe(self, q: RawQuery) -> list[str]:
        return self._dialect.describe(self._conn, q.name, q.sql, list(q.param_names))


def _row_from_columns(query_name: str, names: list[str], schema: _Schema) -> RowType:
    """Build a RowType for an output column list, reusing a table struct if it matches."""
    cols = tuple(names)
    reused = schema.reuse(cols)
    if reused is not None:
        table = next(t for t in schema.tables if t.name == reused)
        return RowType(name=reused, columns=table.columns, reused_table=reused)
    columns = tuple(Column(name=n, type=schema.type_of(n)) for n in names)
    return RowType(name=f"{pascal(query_name)}Row", columns=columns, reused_table=None)


def _returning_row(query_name: str, q: RawQuery, schema: _Schema) -> RowType | None:
    """Resolve the row type of an ``INSERT ... RETURNING`` (or None for lastrowid)."""
    m = _RETURNING.search(q.sql)
    if not m:
        return None  # plain ``<!`` insert → lastrowid (int), no row struct
    clause = m.group(1).strip()
    target = _INSERT_INTO.search(q.sql)
    table = schema.table_by_sql(_unquote(target.group(1))) if target else None

    if clause == "*":
        if table is not None:
            return RowType(name=table.name, columns=table.columns, reused_table=table.name)
        return RowType(name=f"{pascal(query_name)}Row", columns=(Column("rowid", "int"),))

    names = [c.strip().split()[-1].strip('"`') for c in clause.split(",")]
    return _row_from_columns(query_name, names, schema)


def _target_table(sql: str, schema: _Schema) -> Table | None:
    """The single table a mutation writes, if the SQL names one unambiguously.

    Only INSERT/UPDATE/DELETE have one — a SELECT can join several, and picking
    one of those to type its params against would guess wrong, so those return
    None and fall back to the map-wide lookup.
    """
    for pat in (_INSERT_INTO, _UPDATE, _DELETE_FROM):
        m = pat.search(sql)
        if m:
            return schema.table_by_sql(_unquote(m.group(1)))
    return None


def _resolve_params(q: RawQuery, schema: _Schema) -> tuple[Param, ...]:
    # A param named after a column adopts that column's type. Prefer the query's
    # own target table, where a name is unambiguous, over the map-wide bare-name
    # lookup — that one collapses to Any whenever a column name means different
    # types in different tables (`price` is `float` in one, `float | None` in
    # another), which is exactly the case that left hand-written INSERT params
    # untyped even though the target column's type was known all along.
    table = _target_table(q.sql, schema)
    local = {c.name: c.type for c in table.columns} if table else {}
    return tuple(Param(name=p, type=local.get(p) or schema.type_of(p)) for p in q.param_names)


def resolve(raws: list[RawQuery], dialect: Dialect, *, crud: bool = True) -> Module:
    migrations_raw = sorted((q for q in raws if _is_migration(q)), key=lambda q: q.name)
    conn = dialect.schema_conn([q.sql for q in migrations_raw])
    schema = _Schema(dialect, conn)

    queries: list[Query] = []
    for q in raws:
        if _is_migration(q):
            continue
        row: RowType | None = None
        if q.op is Op.INSERT_RETURNING:
            row = _returning_row(q.name, q, schema)
        elif q.op.has_output:
            row = _row_from_columns(q.name, schema.describe(q), schema)
        queries.append(
            Query(
                name=q.name,
                op=q.op,
                sql=q.sql,
                doc=q.doc,
                params=_resolve_params(q, schema),
                row=row,
            )
        )

    # Auto-CRUD per table; hand-written names above win on collision.
    if crud:
        queries.extend(crud_queries(tuple(schema.tables), {q.name for q in queries}))

    migrations = tuple(Query(name=q.name, op=q.op, sql=q.sql, doc=q.doc, params=(), row=None) for q in migrations_raw)
    return Module(
        tables=tuple(schema.tables),
        queries=tuple(queries),
        migrations=migrations,
        schema_ddl=dialect.schema_ddl(conn),
    )
