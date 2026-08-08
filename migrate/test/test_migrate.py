"""Tests for the migration system: reconcile, datamods, the Migrator hook."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from pathlib import Path

import pytest
from anosqlc_migrate import AsyncMigrator, Migrator, ReconcileError, reconcile, run_datamods
from anosqlc_runtime import AsyncConnectionBuilder, ConnectionBuilder

V1 = "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, a TEXT NOT NULL);"
# The declared end-state: t gains a nullable col + a constant-default col; a new table + index.
V2 = """
CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, a TEXT NOT NULL, b TEXT, c INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS u (k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS u_v ON u (v);
"""


def _cols(conn, table):
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def test_reconcile_creates_then_adds_columns():
    conn = sqlite3.connect(":memory:")
    assert reconcile(conn, V1) == []  # fresh: CREATE only
    conn.execute("INSERT INTO t (a) VALUES ('x')")
    applied = reconcile(conn, V2)
    assert any('ADD COLUMN "b"' in d for d in applied) and any('ADD COLUMN "c"' in d for d in applied)
    assert _cols(conn, "t") == {"id", "a", "b", "c"}
    assert conn.execute("SELECT c FROM t").fetchone()[0] == 0  # constant default backfilled


def test_reconcile_adds_column_before_indexing_it():
    # The legacy case: a table that predates a column the declared schema now
    # indexes. Reconcile must ADD the column before the declared CREATE INDEX runs,
    # or the index create fails "no such column". Regression for the ALTER-then-
    # executescript ordering.
    conn = sqlite3.connect(":memory:")
    reconcile(conn, "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, a TEXT NOT NULL);")  # no `tag` yet
    conn.execute("INSERT INTO t (a) VALUES ('x')")
    declared = (
        "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, a TEXT NOT NULL, tag TEXT);\n"
        "CREATE INDEX IF NOT EXISTS t_tag ON t (tag);"
    )
    applied = reconcile(conn, declared)
    assert any('ADD COLUMN "tag"' in d for d in applied)
    assert "tag" in _cols(conn, "t")
    assert "t_tag" in {r[1] for r in conn.execute('PRAGMA index_list("t")').fetchall()}


def test_reconcile_is_idempotent_and_never_drops():
    conn = sqlite3.connect(":memory:")
    reconcile(conn, V2)
    assert reconcile(conn, V2) == []  # nothing to do
    reconcile(conn, V1)  # declaring t without b/c must not drop them
    assert "b" in _cols(conn, "t")


def test_reconcile_refuses_not_null_without_default():
    conn = sqlite3.connect(":memory:")
    reconcile(conn, V1)
    with pytest.raises(ReconcileError, match="t.d"):
        reconcile(conn, "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, a TEXT NOT NULL, d TEXT NOT NULL);")


class _Datamod:
    def __init__(self, name, runs, guard=True):
        self.name, self._runs, self._guard = name, runs, guard

    def should_run(self, conn):
        return self._guard

    def apply(self, conn):
        self._runs.append(self.name)


def test_datamods_run_once_ordered_and_guarded():
    conn = sqlite3.connect(":memory:")
    runs = []
    dms = [_Datamod("0002_b", runs), _Datamod("0001_a", runs), _Datamod("0003_skip", runs, guard=False)]
    assert run_datamods(conn, dms) == ["0001_a", "0002_b"]  # name-ordered; guarded one skipped
    assert run_datamods(conn, dms) == []  # applied ones are in the ledger; guarded re-checks (still false)


def test_migrator_hook_through_builder():
    with tempfile.TemporaryDirectory() as d:
        runs = []
        conn = (
            ConnectionBuilder(str(Path(d) / "t.db"))
            .with_hooks(Migrator(V2, datamods=[_Datamod("0001_x", runs)]))
            .open()
        )
        assert _cols(conn, "t") == {"id", "a", "b", "c"}  # reconciled on open
        assert runs == ["0001_x"]


class _AsyncDatamod:
    def __init__(self, name, runs):
        self.name, self._runs = name, runs

    async def should_run(self, conn):
        return True

    async def apply(self, conn):
        self._runs.append(self.name)


def test_async_migrator_hook_through_builder():
    async def go():
        with tempfile.TemporaryDirectory() as d:
            runs = []
            conn = await (
                AsyncConnectionBuilder(str(Path(d) / "t.db"))
                .with_hooks(AsyncMigrator(V2, datamods=[_AsyncDatamod("0001_x", runs)]))
                .open()
            )
            cols = {r[1] for r in await (await conn.execute('PRAGMA table_info("t")')).fetchall()}
            assert cols == {"id", "a", "b", "c"} and runs == ["0001_x"]
            await conn.close()

    asyncio.run(go())
