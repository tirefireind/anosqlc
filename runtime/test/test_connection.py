"""Tests for the connection builders + open-time hooks."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from anosqlc_runtime import AsyncConnectionBuilder, ConnectionBuilder


class _Recorder:
    def __init__(self):
        self.opened = []

    def on_open(self, conn):
        self.opened.append(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS t (x)")


def test_builder_applies_pragmas_and_runs_hooks():
    with tempfile.TemporaryDirectory() as d:
        rec = _Recorder()
        conn = ConnectionBuilder(str(Path(d) / "t.db")).with_hooks(rec).open()
        assert rec.opened == [conn]  # the hook ran at open
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        conn.execute("INSERT INTO t VALUES (1)")  # the hook created the table


class _AsyncRecorder:
    def __init__(self):
        self.opened = []

    async def on_open(self, conn):
        self.opened.append(conn)
        await conn.execute("CREATE TABLE IF NOT EXISTS t (x)")


def test_async_builder_runs_hooks():
    async def go():
        with tempfile.TemporaryDirectory() as d:
            rec = _AsyncRecorder()
            conn = await AsyncConnectionBuilder(str(Path(d) / "t.db")).with_hooks(rec).open()
            assert rec.opened == [conn]
            await conn.execute("INSERT INTO t VALUES (1)")
            await conn.close()

    asyncio.run(go())
