"""Connection builders with open-time hooks.

``ConnectionBuilder(path).with_hooks(...).open()`` opens a connection with the
house pragmas (WAL, foreign keys, autocommit) and runs each registered **hook**'s
``on_open(conn)`` before handing the connection back. The migrator is one such
hook (see :mod:`anosqlc_runtime.migrator`).

Hooks are lifecycle, not middleware: they fire *at* open, they don't interpose on
the query path. Per-query interception (SQL rewriting, &c.) would be a separate
``middleware`` mechanism, added when there's a real use for it — deliberately not
conflated here.
"""

from __future__ import annotations

import sqlite3
from typing import Protocol, runtime_checkable

#: WAL everywhere; foreign keys on; autocommit (isolation_level=None) so explicit
#: BEGIN/COMMIT — including the generated ``transaction()`` — behaves predictably.
DEFAULT_PRAGMAS: tuple[str, ...] = ("journal_mode=WAL", "foreign_keys=ON", "synchronous=NORMAL", "busy_timeout=30000")
#: How long a connection waits on a database another process is writing, in seconds.
BUSY_TIMEOUT = 30.0


@runtime_checkable
class Hook(Protocol):
    def on_open(self, conn) -> None: ...


@runtime_checkable
class AsyncHook(Protocol):
    async def on_open(self, conn) -> None: ...


class ConnectionBuilder:
    """Build a sync ``sqlite3`` connection with pragmas + open-time hooks."""

    def __init__(
        self,
        path: str,
        *,
        pragmas: tuple[str, ...] = DEFAULT_PRAGMAS,
        check_same_thread: bool = True,
        uri: bool = False,
    ):
        self._path = path
        self._pragmas = pragmas
        self._check_same_thread = check_same_thread
        self._uri = uri  # ``path`` is a ``file:`` URI, e.g. ``?mode=ro`` for a reader.
        self._hooks: list[Hook] = []

    def with_hooks(self, *hooks: Hook) -> ConnectionBuilder:
        self._hooks.extend(hooks)
        return self

    def open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._path,
            isolation_level=None,
            check_same_thread=self._check_same_thread,
            uri=self._uri,
            timeout=BUSY_TIMEOUT,
        )
        for pragma in self._pragmas:
            conn.execute(f"PRAGMA {pragma}")
        for hook in self._hooks:
            hook.on_open(conn)
        return conn


class AsyncConnectionBuilder:
    """Build an ``aiosqlite`` connection with pragmas + open-time hooks."""

    def __init__(self, path: str, *, pragmas: tuple[str, ...] = DEFAULT_PRAGMAS):
        self._path = path
        self._pragmas = pragmas
        self._hooks: list[AsyncHook] = []

    def with_hooks(self, *hooks: AsyncHook) -> AsyncConnectionBuilder:
        self._hooks.extend(hooks)
        return self

    async def open(self):
        import aiosqlite  # noqa: PLC0415 — lazy so sync-only consumers don't import aiosqlite

        conn = await aiosqlite.connect(self._path, isolation_level=None, timeout=BUSY_TIMEOUT)
        for pragma in self._pragmas:
            await conn.execute(f"PRAGMA {pragma}")
        for hook in self._hooks:
            await hook.on_open(conn)
        return conn
