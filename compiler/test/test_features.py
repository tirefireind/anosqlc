"""Compile-time feature tests: schema-checking, JOIN row types, multi-file, CRUD.

These assert against the resolved :class:`Module` / emitted source rather than a
live DB — they're about what the compiler *derives*, not runtime behaviour.
"""

from __future__ import annotations

import pytest
from anosqlc.codegen import Options
from anosqlc.compile import compile_texts
from anosqlc.dialect import get_dialect
from anosqlc.model import SchemaError
from anosqlc.parse import parse_sql
from anosqlc.resolve import resolve


def _module(sql: str, crud: bool = True):
    return resolve(parse_sql(sql), get_dialect("sqlite3"), crud=crud)


def test_schema_check_rejects_unknown_column():
    # Each query is prepared against the migrated schema at compile time, so a
    # reference to a column that doesn't exist fails the build (named).
    sql = """
    -- name: migration_0001_t#
    CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT);

    -- name: bad
    SELECT id, nope FROM t;
    """
    with pytest.raises(SchemaError, match="query 'bad'"):
        _module(sql)


def test_schema_check_rejects_unknown_table():
    sql = """
    -- name: migration_0001_t#
    CREATE TABLE t (id INTEGER PRIMARY KEY);

    -- name: bad
    SELECT * FROM nonexistent;
    """
    with pytest.raises(SchemaError):
        _module(sql)


def test_join_generates_multi_table_projection_row():
    # A JOIN selecting columns from two tables yields a fresh projection struct
    # (not a table alias) whose columns/types are resolved across both tables.
    sql = """
    -- name: migration_0001#
    CREATE TABLE author (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
    CREATE TABLE book (id INTEGER PRIMARY KEY, author_id INTEGER, title TEXT NOT NULL);

    -- name: books-with-author
    SELECT book.title, author.name
    FROM book JOIN author ON author.id = book.author_id;
    """
    mod = _module(sql, crud=False)
    q = next(q for q in mod.queries if q.name == "books_with_author")
    assert q.row.reused_table is None  # a projection, not a single-table alias
    cols = {c.name: c.type for c in q.row.columns}
    assert cols == {"title": "str", "name": "str"}  # types resolved across both tables


def test_multi_file_specs_compile_together():
    # One model's schema and another file's query compile into a single driver.
    schema = """
    -- name: migration_0001#
    CREATE TABLE a (id INTEGER PRIMARY KEY);
    """
    queries = """
    -- name: count-a?
    SELECT COUNT(*) AS n FROM a;
    """
    src = compile_texts([schema, queries], Options(crud=False, source="multi"))
    assert "class A:" in src
    assert "def count_a(" in src


def test_insert_omits_only_autoincrement_not_natural_int_pk():
    sql = """
    -- name: migration_0001#
    CREATE TABLE auto (id INTEGER PRIMARY KEY AUTOINCREMENT, x TEXT);
    CREATE TABLE nat (k INTEGER PRIMARY KEY, x TEXT);
    """
    mod = _module(sql)
    by_name = {q.name: q for q in mod.queries}
    # autoincrement id is DB-assigned -> omitted from insert
    assert [p.name for p in by_name["insert_auto"].params] == ["x"]
    # a natural INTEGER PRIMARY KEY must be supplied
    assert [p.name for p in by_name["insert_nat"].params] == ["k", "x"]
    # OR REPLACE only for the natural-key table (no id churn there)
    assert "replace_nat" in by_name
    assert "replace_auto" not in by_name


def test_crud_toggle():
    sql = """
    -- name: migration_0001#
    CREATE TABLE a (id INTEGER PRIMARY KEY, x TEXT);
    """
    names = {q.name for q in _module(sql, crud=True).queries}
    assert {"insert_a", "get_a", "list_a", "update_a", "delete_a", "upsert_a"} <= names
    assert not any(q.name.startswith(("insert_", "get_", "upsert_")) for q in _module(sql, crud=False).queries)
