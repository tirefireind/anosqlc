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


def test_mutation_param_typed_from_its_target_table():
    # `amount` is float in one table and float | None in another, so the map-wide
    # bare-name lookup is ambiguous and falls back to Any. A hand-written INSERT
    # names its target table, so its param takes that table's column type instead.
    sql = """
    -- name: migration_0001#
    CREATE TABLE firm (id INTEGER PRIMARY KEY, amount REAL NOT NULL);
    CREATE TABLE loose (id INTEGER PRIMARY KEY, amount REAL);
    -- name: set_loose<!
    INSERT INTO loose (id, amount) VALUES (:id, :amount) RETURNING *;
    -- name: set_firm<!
    INSERT INTO firm (id, amount) VALUES (:id, :amount) RETURNING *;
    """
    by_name = {q.name: q for q in _module(sql).queries}
    loose = {p.name: p.type for p in by_name["set_loose"].params}
    firm = {p.name: p.type for p in by_name["set_firm"].params}
    # Same param name, opposite tables: each takes its own target's type, and
    # neither collapses to Any the way the ambiguous bare-name lookup would.
    assert loose["amount"] == "float | None"
    assert firm["amount"] == "float"


def test_select_param_stays_on_the_bare_name_lookup():
    # A SELECT can join several tables, so there is no single target to type its
    # params against — an unambiguous column name still resolves, and a genuinely
    # ambiguous one is left Any rather than guessed.
    sql = """
    -- name: migration_0001#
    CREATE TABLE t (id INTEGER PRIMARY KEY, label TEXT NOT NULL);
    -- name: by_label
    SELECT * FROM t WHERE label = :label;
    """
    q = {x.name: x for x in _module(sql).queries}["by_label"]
    assert {p.name: p.type for p in q.params}["label"] == "str"


def test_crud_toggle():
    sql = """
    -- name: migration_0001#
    CREATE TABLE a (id INTEGER PRIMARY KEY, x TEXT);
    """
    names = {q.name for q in _module(sql, crud=True).queries}
    assert {"insert_a", "get_a", "list_a", "update_a", "delete_a", "upsert_a"} <= names
    assert not any(q.name.startswith(("insert_", "get_", "upsert_")) for q in _module(sql, crud=False).queries)
