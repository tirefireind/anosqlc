"""The anosqlc intermediate representation and shared naming/type helpers.

anosqlc is a SQL-to-Python *compiler* (the "data-unmodel"): it consumes ``.sql``
files written in the anosql ``-- name:`` dialect and statically emits an explicit,
typed Python driver — inert row/table structs plus typed query functions. This
module holds the IR those stages pass between, plus the pure helpers (identifier
casing, SQLite-affinity → Python type) they share.

Nothing here touches a database or generates code; it is plain data + functions.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import NamedTuple


class Op(Enum):
    """The operation a query performs, decoded from its ``-- name:`` suffix.

    The suffix grammar is inherited from anosql/aiosql:

    ====== ===================== ===================================
    suffix Op                    generated return
    ====== ===================== ===================================
    (none) ``SELECT``            ``list[Row]``
    ``?``  ``SELECT_ONE``        ``Row | None``
    ``!``  ``MODIFY``            ``int`` (rowcount)
    ``<!`` ``INSERT_RETURNING``  ``list[Row]`` (RETURNING) / ``int`` (lastrowid)
    ``*!`` ``MODIFY_MANY``       ``int`` (rowcount, via ``executemany``)
    ``#``  ``SCRIPT``            ``None`` (used for migrations)
    ====== ===================== ===================================
    """

    SELECT = "select"
    SELECT_ONE = "select_one"
    MODIFY = "modify"
    INSERT_RETURNING = "insert_returning"
    MODIFY_MANY = "modify_many"
    SCRIPT = "script"

    @property
    def has_output(self) -> bool:
        """Whether the op yields rows we must synthesise a row type for."""
        return self in (Op.SELECT, Op.SELECT_ONE, Op.INSERT_RETURNING)


# Map of ``-- name:`` suffix -> Op. Order matters: longest suffix first so ``<!``
# and ``*!`` are matched before the bare ``!``.
_SUFFIXES: tuple[tuple[str, Op], ...] = (
    ("<!", Op.INSERT_RETURNING),
    ("*!", Op.MODIFY_MANY),
    ("!", Op.MODIFY),
    ("#", Op.SCRIPT),
    ("?", Op.SELECT_ONE),
)


def op_from_name(raw_name: str) -> tuple[str, Op]:
    """Split a raw ``-- name:`` token into (name-without-suffix, Op).

    The bare name (no suffix) is a plain ``SELECT``.
    """
    for suffix, op in _SUFFIXES:
        if raw_name.endswith(suffix):
            return raw_name[: -len(suffix)], op
    return raw_name, Op.SELECT


class Param(NamedTuple):
    """A ``:named`` bind parameter of a query, with its inferred Python type."""

    name: str  # python identifier
    type: str  # python type annotation source, e.g. "int", "str", "Any"


class Column(NamedTuple):
    """One output column of a table or query row, with its Python type."""

    name: str  # python identifier (the SQL column / alias)
    type: str  # python type annotation source


class RowType(NamedTuple):
    """The resolved output struct of a query.

    ``reused_table`` is set when the query's columns exactly match a table's, so
    the emitter aliases the shared table struct instead of minting a duplicate
    (the orm-lite win: ``SELECT *`` and inserts share one inert type).
    """

    name: str  # generated class name (PascalCase)
    columns: tuple[Column, ...]
    reused_table: str | None = None


class Query(NamedTuple):
    """A single named query parsed from a ``.sql`` file."""

    name: str  # python identifier (snake_case)
    op: Op
    sql: str  # processed, single-line SQL body (no leading comments)
    doc: str  # docstring assembled from ``-- ...`` lines
    params: tuple[Param, ...]
    row: RowType | None  # None for ops with no row output


class Table(NamedTuple):
    """A table or view discovered in the migrated ``:memory:`` schema."""

    name: str  # generated class name (PascalCase)
    table: str  # SQL table/view name
    columns: tuple[Column, ...]
    pk: tuple[str, ...] = ()  # primary-key column names, in key order ('' for views)
    unique_indexes: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (index_name, cols), excl. pk
    autoincrement: str | None = None  # the auto-assigned pk column, if any (omitted on insert)


class SchemaError(Exception):
    """A query failed to compile against the migrated schema.

    Raised when the compile-time dummy-evaluation of a query (it is prepared
    against the real ``:memory:`` schema) fails — e.g. it references a column or
    table that does not exist. This is anosqlc's compile-time schema check.
    """


class Module(NamedTuple):
    """Everything one generated module needs: schema structs + queries."""

    tables: tuple[Table, ...]
    queries: tuple[Query, ...]
    migrations: tuple[Query, ...]  # SCRIPT queries named ``migration_*``, ordered
    schema_ddl: str = ""  # canonical end-state CREATE DDL (the reconcile target)


# --- identifier casing -------------------------------------------------------

_NON_IDENT = re.compile(r"[^0-9a-zA-Z]+")


def snake(name: str) -> str:
    """Normalise an arbitrary name to a snake_case Python identifier.

    anosql historically maps ``-`` to ``_``; we generalise to any separator and
    guard against a leading digit.
    """
    s = _NON_IDENT.sub("_", name).strip("_").lower()
    if s and s[0].isdigit():
        s = "_" + s
    return s


def pascal(name: str) -> str:
    """Map an arbitrary name to a PascalCase class name."""
    parts = [p for p in _NON_IDENT.split(name) if p]
    out = "".join(p[:1].upper() + p[1:] for p in parts)
    if out and out[0].isdigit():
        out = "_" + out
    return out or "Row"


# --- SQLite type affinity → Python type --------------------------------------


def affinity_type(declared: str, *, nullable: bool) -> str:
    """Map a SQLite *declared* column type to a Python type-annotation string.

    Follows SQLite's affinity rules (https://www.sqlite.org/datatype3.html) with
    two pragmatic extensions: ``BOOL...`` -> ``bool`` and an empty/unknown
    declaration -> ``Any`` rather than ``bytes`` (BLOB affinity), since an
    untyped expression column is far more common than a real blob.
    """
    d = (declared or "").upper()
    if not d:
        base = "Any"
    elif "BOOL" in d:
        base = "bool"
    elif "INT" in d:
        base = "int"
    elif "CHAR" in d or "CLOB" in d or "TEXT" in d:
        base = "str"
    elif "BLOB" in d:
        base = "bytes"
    elif "REAL" in d or "FLOA" in d or "DOUB" in d:
        base = "float"
    else:
        # NUMERIC affinity (DECIMAL, NUMERIC, DATE, DATETIME, ...). SQLite stores
        # these as whatever fits; int|float is the honest Python shape.
        base = "int | float"
    if nullable and base != "Any":
        return f"{base} | None"
    return base
