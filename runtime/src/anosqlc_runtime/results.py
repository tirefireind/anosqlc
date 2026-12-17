"""Lazy, chainable result builders for compiled SELECTs.

The constant half of a generated driver's read path. A generated ``many``-query
method returns a :class:`Result` (or :class:`AsyncResult`) bound to the
connection, the base SQL, and the row mapper; nothing runs until the caller
iterates or calls ``.fetchall()`` / ``.fetchone()``. ``.filter()`` /
``.filter_in()`` / ``.order_by()`` / ``.limit()`` / ``.offset()`` return a *new*
builder, composing clauses onto the base query as a subquery wrapper so they stay
valid even when the base has its own ``WHERE`` / ``ORDER BY`` / ``LIMIT``.

This code is identical for every generated module, so it lives here and is
imported, not re-emitted. Filter/order columns are validated against the row's
fields at call time, so the only thing interpolated into SQL is a fixed operator
token; every value is a bound parameter.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from anosqlc_runtime.timing import named_query

if TYPE_CHECKING:
    import sqlite3

    import aiosqlite

_T = TypeVar("_T")

#: Scalar comparison modes for ``.filter(col, value, mode=...)`` → SQL operator.
FILTER_OPS = {"eq": "=", "neq": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
#: Every accepted ``.filter()`` mode (scalar ops plus set membership).
FILTER_MODES = (*FILTER_OPS, "in", "notin")


def _make_filters(fields: tuple[str, ...], args: tuple, mode: str, kwargs: dict) -> tuple:
    """Validate and normalise a ``.filter()`` call into (column, mode, value) triples.

    ``.filter(col=value)`` kwargs are always eq; ``.filter(col, value, mode=...)``
    carries the mode. Every column is checked against the row's fields, so an
    order-by/where column can never be an injection vector.
    """
    if mode not in FILTER_MODES:
        raise ValueError(f"unknown filter mode: {mode!r}")
    out = []
    if args:
        if len(args) != 2:
            raise TypeError("filter(column, value, *, mode=...) takes one column and one value")
        col, val = args
        if col not in fields:
            raise ValueError(f"cannot filter on unknown column: {col!r}")
        out.append((col, mode, val))
    for col, val in kwargs.items():
        if col not in fields:
            raise ValueError(f"cannot filter on unknown column: {col!r}")
        out.append((col, "eq", val))
    return tuple(out)


def _make_tuple_filter(fields: tuple[str, ...], columns, values, negate: bool) -> tuple:
    """Validate a ``.filter_in()`` call into a single (columns, mode, rows) triple.

    ``columns`` is a *tuple* of column names (each checked against the row's
    fields, so none can be injected) and ``rows`` is a tuple of value tuples,
    each the same width as ``columns``. Carried alongside scalar filters; the
    tuple ``columns`` is what tells :func:`_apply_clauses` to emit a row-value
    ``IN`` instead of a scalar comparison.
    """
    cols = tuple(columns)
    if not cols:
        raise TypeError("filter_in requires at least one column")
    for c in cols:
        if c not in fields:
            raise ValueError(f"cannot filter on unknown column: {c!r}")
    rows = tuple(tuple(v) for v in values)
    for row in rows:
        if len(row) != len(cols):
            raise ValueError(f"filter_in row {row!r} does not match {len(cols)} column(s)")
    return (cols, "notin" if negate else "in", rows)


def _tuple_in_cond(cols: tuple, fmode: str, rows: tuple, i: int, params: dict) -> str:
    """Render a row-value membership condition, binding every value.

    ``(c1, c2) IN (VALUES (:p, :p), ...)`` (or ``NOT IN``). Only the quoted
    column names are interpolated — already validated in :func:`_make_tuple_filter`
    — so there is no injection surface. An empty ``rows`` degenerates to a
    constant (matches nothing for ``IN``, everything for ``NOT IN``), mirroring
    the scalar empty-``in`` behaviour.
    """
    if not rows:
        return "0" if fmode == "in" else "1"
    qcols = "(" + ", ".join(f'"{c}"' for c in cols) + ")"
    tuples = []
    for r, row in enumerate(rows):
        placeholders = []
        for c, v in enumerate(row):
            key = f"_anosqlc_t{i}_{r}_{c}"
            params[key] = v
            placeholders.append(f":{key}")
        tuples.append("(" + ", ".join(placeholders) + ")")
    joiner = " IN (VALUES " if fmode == "in" else " NOT IN (VALUES "
    return qcols + joiner + ", ".join(tuples) + ")"


def _apply_clauses(sql: str, params: dict, filters: tuple, order: tuple, limit, offset) -> tuple[str, dict]:
    """Compose filter/order_by/limit/offset onto a base query.

    The base is wrapped as a subquery so the composition stays valid even if it
    has its own ``WHERE`` / ``ORDER BY`` / ``LIMIT``. Filter columns are validated
    at call time (see :func:`_make_filters`), so the only interpolation here is the
    fixed operator token; every value is bound.
    """
    if not filters and not order and limit is None and offset is None:
        return sql, params
    out = "SELECT * FROM (" + sql.rstrip().rstrip(";") + ")"
    params = dict(params)
    if filters:
        conds = []
        for i, (col, fmode, val) in enumerate(filters):
            if isinstance(col, tuple):  # row-value membership from .filter_in()
                conds.append(_tuple_in_cond(col, fmode, val, i, params))
                continue
            qc = f'"{col}"'
            if fmode in ("in", "notin"):
                if not val:
                    conds.append("0" if fmode == "in" else "1")  # empty IN / NOT IN
                    continue
                placeholders = []
                for j, v in enumerate(val):
                    key = f"_anosqlc_f{i}_{j}"
                    params[key] = v
                    placeholders.append(f":{key}")
                joiner = " IN (" if fmode == "in" else " NOT IN ("
                conds.append(qc + joiner + ", ".join(placeholders) + ")")
            elif val is None and fmode in ("eq", "neq"):
                conds.append(qc + (" IS NULL" if fmode == "eq" else " IS NOT NULL"))
            else:
                key = f"_anosqlc_f{i}"
                params[key] = val
                conds.append(f"{qc} {FILTER_OPS[fmode]} :{key}")
        out += " WHERE " + " AND ".join(conds)
    if order:
        # A column keeps its first position as a sort key, but a later order_by()
        # for the same column overrides its direction (last-direction-wins).
        directions: dict = {}
        seq: list = []
        for col, desc in order:
            if col not in directions:
                seq.append(col)
            directions[col] = desc
        out += " ORDER BY " + ", ".join(f'"{c}"' + (" DESC" if directions[c] else " ASC") for c in seq)
    if limit is not None or offset is not None:
        out += " LIMIT " + (":_anosqlc_limit" if limit is not None else "-1")
        if limit is not None:
            params["_anosqlc_limit"] = limit
        if offset is not None:
            out += " OFFSET :_anosqlc_offset"
            params["_anosqlc_offset"] = offset
    return out, params


class Result(Generic[_T]):
    """Lazy, chainable result of a sync SELECT.

    Iterate to stream rows one at a time, or call ``.fetchall()`` /
    ``.fetchone()``. ``.filter()`` / ``.order_by()`` / ``.limit()`` /
    ``.offset()`` return a new builder; nothing runs until the result is
    consumed. Pure read.
    """

    __slots__ = ("_conn", "_fields", "_filters", "_limit", "_mapper", "_name", "_offset", "_order", "_params", "_sql")

    def __init__(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: dict,
        mapper: Callable[[Any], _T],
        fields: tuple[str, ...],
        filters: tuple = (),
        order: tuple = (),
        limit: int | None = None,
        offset: int | None = None,
        *,
        name: str = "statement",
    ) -> None:
        self._conn = conn
        self._sql = sql
        self._params = params
        self._mapper = mapper
        self._fields = fields
        self._filters = filters
        self._order = order
        self._limit = limit
        self._offset = offset
        self._name = name

    def _copy(self, *, filters=None, order=None, limit=None, offset=None) -> Result[_T]:
        return Result(
            self._conn,
            self._sql,
            self._params,
            self._mapper,
            self._fields,
            self._filters if filters is None else filters,
            self._order if order is None else order,
            self._limit if limit is None else limit,
            self._offset if offset is None else offset,
            name=self._name,
        )

    def filter(self, *args, mode: str = "eq", **kwargs) -> Result[_T]:
        """Narrow the result: ``.filter(col=value)`` (eq) or ``.filter(col, value,
        mode=...)`` where mode is eq/neq/in/notin/lt/le/gt/ge. AND-combined; the
        column is validated against the row's fields (so it can't be injected).
        """
        return self._copy(filters=self._filters + _make_filters(self._fields, args, mode, kwargs))

    def filter_in(self, columns, values, *, negate: bool = False) -> Result[_T]:
        """Keep rows whose ``columns`` tuple is a member of ``values``.

        ``.filter_in(("connector", "subject"), [(c1, s1), (c2, s2)])`` →
        ``WHERE (connector, subject) IN ((c1, s1), (c2, s2))``; ``negate=True``
        emits ``NOT IN``. This is the multi-column companion to
        ``.filter(col, vals, mode="in")``. Every column is validated against the
        row's fields (so it can't be injected) and every value is bound. An empty
        ``values`` matches nothing (everything, negated).
        """
        return self._copy(filters=self._filters + (_make_tuple_filter(self._fields, columns, values, negate),))

    def order_by(self, column: str, *, desc: bool = False) -> Result[_T]:
        if column not in self._fields:
            raise ValueError(f"cannot order_by unknown column: {column!r}")
        return self._copy(order=(*self._order, (column, desc)))

    def limit(self, n: int) -> Result[_T]:
        return self._copy(limit=int(n))

    def offset(self, n: int) -> Result[_T]:
        return self._copy(offset=int(n))

    def _exec(self) -> sqlite3.Cursor:
        sql, params = _apply_clauses(self._sql, self._params, self._filters, self._order, self._limit, self._offset)
        return named_query(self._conn, self._name, "execute", sql, params)

    def fetchall(self) -> list[_T]:
        cur = self._exec()
        try:
            return [self._mapper(r) for r in cur.fetchall()]
        finally:
            cur.close()

    def fetchone(self) -> _T | None:
        cur = self._exec()
        try:
            r = cur.fetchone()
            return self._mapper(r) if r is not None else None
        finally:
            cur.close()

    def __iter__(self):
        cur = self._exec()
        try:
            for r in cur:
                yield self._mapper(r)
        finally:
            cur.close()


class AsyncResult(Generic[_T]):
    """Lazy, chainable result of an async SELECT.

    ``async for`` to stream, or await ``.fetchall()`` / ``.fetchone()``.
    ``.filter()`` / ``.order_by()`` / ``.limit()`` / ``.offset()`` return a new
    builder. Pure read.
    """

    __slots__ = ("_conn", "_sql", "_params", "_mapper", "_fields", "_filters", "_order", "_limit", "_offset")

    def __init__(
        self,
        conn: aiosqlite.Connection,
        sql: str,
        params: dict,
        mapper: Callable[[Any], _T],
        fields: tuple[str, ...],
        filters: tuple = (),
        order: tuple = (),
        limit: int | None = None,
        offset: int | None = None,
    ) -> None:
        self._conn = conn
        self._sql = sql
        self._params = params
        self._mapper = mapper
        self._fields = fields
        self._filters = filters
        self._order = order
        self._limit = limit
        self._offset = offset

    def _copy(self, *, filters=None, order=None, limit=None, offset=None) -> AsyncResult[_T]:
        return AsyncResult(
            self._conn,
            self._sql,
            self._params,
            self._mapper,
            self._fields,
            self._filters if filters is None else filters,
            self._order if order is None else order,
            self._limit if limit is None else limit,
            self._offset if offset is None else offset,
        )

    def filter(self, *args, mode: str = "eq", **kwargs) -> AsyncResult[_T]:
        """Narrow the result: ``.filter(col=value)`` (eq) or ``.filter(col, value,
        mode=...)`` where mode is eq/neq/in/notin/lt/le/gt/ge. AND-combined; the
        column is validated against the row's fields (so it can't be injected).
        """
        return self._copy(filters=self._filters + _make_filters(self._fields, args, mode, kwargs))

    def filter_in(self, columns, values, *, negate: bool = False) -> AsyncResult[_T]:
        """Keep rows whose ``columns`` tuple is a member of ``values``.

        ``.filter_in(("connector", "subject"), [(c1, s1), (c2, s2)])`` →
        ``WHERE (connector, subject) IN ((c1, s1), (c2, s2))``; ``negate=True``
        emits ``NOT IN``. This is the multi-column companion to
        ``.filter(col, vals, mode="in")``. Every column is validated against the
        row's fields (so it can't be injected) and every value is bound. An empty
        ``values`` matches nothing (everything, negated).
        """
        return self._copy(filters=self._filters + (_make_tuple_filter(self._fields, columns, values, negate),))

    def order_by(self, column: str, *, desc: bool = False) -> AsyncResult[_T]:
        if column not in self._fields:
            raise ValueError(f"cannot order_by unknown column: {column!r}")
        return self._copy(order=(*self._order, (column, desc)))

    def limit(self, n: int) -> AsyncResult[_T]:
        return self._copy(limit=int(n))

    def offset(self, n: int) -> AsyncResult[_T]:
        return self._copy(offset=int(n))

    async def _exec(self) -> aiosqlite.Cursor:
        sql, params = _apply_clauses(self._sql, self._params, self._filters, self._order, self._limit, self._offset)
        return await self._conn.execute(sql, params)

    async def fetchall(self) -> list[_T]:
        cur = await self._exec()
        try:
            return [self._mapper(r) for r in await cur.fetchall()]
        finally:
            await cur.close()

    async def fetchone(self) -> _T | None:
        cur = await self._exec()
        try:
            r = await cur.fetchone()
            return self._mapper(r) if r is not None else None
        finally:
            await cur.close()

    async def __aiter__(self):
        cur = await self._exec()
        try:
            async for r in cur:
                yield self._mapper(r)
        finally:
            await cur.close()
