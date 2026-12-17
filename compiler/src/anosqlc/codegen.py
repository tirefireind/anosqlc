"""Render an inert, typed Python driver module from a resolved :class:`Module`.

Code generation is **template-driven**: the structure of the emitted module lives
in jinja2 templates loaded as package resources (``anosqlc/templates/*.j2``), not
in inline Python string formatting. This module's job is only to (a) flatten the
IR into a plain render context and (b) drive jinja. Layout decisions — class
shape, indentation, sync vs async — belong in the templates.

The output is a self-contained ``.py``: module-level structs (the data-unmodel —
inert, connection-free) shared by a synchronous ``Queries`` and an asynchronous
``AsyncQueries`` class, each a connection-bound handle returning those structs.
"""

from __future__ import annotations

import json
import keyword
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

import jinja2
from anosqlc.model import Column, Module, Op, Query

_BACKENDS = ("dataclass", "namedtuple")


@dataclass(frozen=True)
class Options:
    backend: str = "dataclass"
    frozen: bool = False
    driver: str = "sqlite3"
    dialect: str = "sqlite3"
    crud: bool = True  # auto-generate CRUD per table (hand-written queries override)
    # Map rows to structs by COLUMN NAME instead of by position. The default
    # (positional, `Row(*row)`) is correct when the live DB's physical column
    # order matches the declared schema — true for greenfield DBs anosqlc owns.
    # For a legacy DB whose columns were added out-of-order by historical ALTERs,
    # `SELECT *` order won't match the declared struct, so positional mapping
    # mis-assigns fields; `by_name` (`Row(col=row["col"], ...)`) is order-robust.
    # It requires the connection to use a name-accessible row factory
    # (sqlite3.Row / aiosqlite.Row).
    by_name: bool = False
    module_doc: str = "Generated SQL driver. Inert structs + sync/async query classes."
    source: str = "<unknown>"

    def __post_init__(self) -> None:
        if self.backend not in _BACKENDS:
            raise ValueError(f"unknown backend {self.backend!r} (have {list(_BACKENDS)})")
        if self.backend == "namedtuple" and not self.frozen:
            raise ValueError(
                "the 'namedtuple' backend is immutable; it requires frozen=True. "
                "Use the default 'dataclass' backend for mutable records."
            )


# --- jinja environment (templates loaded as package resources) ---------------


def _pyliteral(value: str) -> str:
    """Render a string as a safe Python string literal (for embedded SQL)."""
    return json.dumps(value)


def _safe_field(name: str) -> str:
    """Make a column name a valid, non-keyword Python attribute name."""
    if name.isidentifier() and not keyword.iskeyword(name):
        return name
    return name + "_" if name.isidentifier() else "f_" + "".join(c if c.isalnum() else "_" for c in name)


@cache
def _env() -> jinja2.Environment:
    def load(name: str) -> str:
        return (files("anosqlc") / "templates" / name).read_text(encoding="utf-8")

    env = jinja2.Environment(
        loader=jinja2.FunctionLoader(load),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        undefined=jinja2.StrictUndefined,
    )
    env.filters["pyliteral"] = _pyliteral
    env.filters["safe_field"] = _safe_field
    return env


# --- IR → render context -----------------------------------------------------

_KIND = {
    Op.SELECT: "many",  # pure read -> lazy result builder
    Op.SELECT_ONE: "one",
    Op.MODIFY: "modify",
    Op.MODIFY_MANY: "modify_many",
    Op.SCRIPT: "script",
}


def _kind(q: Query) -> str:
    if q.op is Op.INSERT_RETURNING:
        # Side-effecting: always eager. RETURNING rows -> list; else lastrowid.
        return "returning_rows" if q.row is not None else "lastrowid"
    return _KIND[q.op]


def _query_ctx(q: Query) -> dict:
    return {
        "name": q.name,
        "doc": q.doc,
        "kind": _kind(q),
        "sql": q.sql,
        "row": q.row.name if q.row else None,
        "row_fields": [c.name for c in q.row.columns] if q.row else [],
        "params": [{"name": p.name, "type": p.type} for p in q.params],
    }


def _struct_ctx(name: str, columns: tuple[Column, ...]) -> dict:
    return {"name": name, "columns": [{"name": c.name, "type": c.type} for c in columns]}


def _distinct_query_rows(module: Module) -> list[dict]:
    """Per-query row structs that are NOT aliases of a shared table struct."""
    out: list[dict] = []
    seen: set[str] = set()
    table_names = {t.name for t in module.tables}
    for q in module.queries:
        if q.row and q.row.name not in table_names and q.row.reused_table is None and q.row.name not in seen:
            seen.add(q.row.name)
            out.append(_struct_ctx(q.row.name, q.row.columns))
    return out


def _context(module: Module, opts: Options) -> dict:
    needs_iterable = any(q.op is Op.MODIFY_MANY for q in module.queries)
    needs_result = any(_kind(q) == "many" for q in module.queries)
    needs_any = (
        any(c.type == "Any" for t in module.tables for c in t.columns)
        or any(
            (q.row and any(c.type == "Any" for c in q.row.columns)) or any(p.type == "Any" for p in q.params)
            for q in module.queries
        )
        or needs_iterable  # Iterable[Any]
    )
    # collections.abc: Iterator/AsyncIterator are always needed (transaction()).
    abc_names = ["AsyncIterator", "Iterator"]
    if needs_iterable:
        abc_names.append("Iterable")
    typing_names = ["TYPE_CHECKING"]
    if needs_any:
        typing_names.append("Any")
    if opts.backend == "namedtuple":
        typing_names.append("NamedTuple")
    # Constant base classes come from anosqlc_runtime; the result builders only
    # when a SELECT needs them, the connection factory machinery always.
    runtime_names = ["AsyncConnectionBuilder", "ConnectionBuilder", "DEFAULT_PRAGMAS", "named_query"]
    if needs_result:
        runtime_names += ["AsyncResult", "Result"]

    return {
        "source": opts.source,
        "backend": opts.backend,
        "frozen": opts.frozen,
        "by_name": opts.by_name,
        "dialect": opts.dialect,
        "module_doc": opts.module_doc,
        "needs_iterable": needs_iterable,
        "needs_result": needs_result,
        "needs_sha": bool(module.migrations),
        "abc_imports": ", ".join(sorted(abc_names)),
        "typing_imports": ", ".join(sorted(typing_names)),
        "runtime_imports": ", ".join(sorted(runtime_names)),
        "schema": module.schema_ddl,
        "tables": [{**_struct_ctx(t.name, t.columns), "table": t.table} for t in module.tables],
        "query_rows": _distinct_query_rows(module),
        "migrations": [{"name": m.name, "sql": m.sql} for m in module.migrations],
        "queries": [_query_ctx(q) for q in module.queries],
    }


def emit(module: Module, opts: Options) -> str:
    text = _env().get_template("module.py.j2").render(**_context(module, opts))
    return _tidy(text)


def _tidy(text: str) -> str:
    """Collapse any run of 3+ blank lines to 2 and end with a single newline.

    A whitespace safety net so the templates can stay readable without
    pixel-counting blank lines; it never rewrites code, only blank runs.
    """
    out: list[str] = []
    blanks = 0
    for line in text.splitlines():
        if line.strip() == "":
            blanks += 1
            if blanks <= 2:
                out.append("")
        else:
            blanks = 0
            out.append(line)
    return "\n".join(out).rstrip() + "\n"
