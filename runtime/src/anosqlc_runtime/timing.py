"""Optional timing at the synchronous SQLite call boundary.

The observer sees only static operation names, elapsed time, and a bounded
outcome. In particular we do not use SQLite's expanded-SQL trace callback.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic_ns
from typing import Literal, cast

Operation = Literal["execute", "executemany", "executescript"]
Phase = Literal["execute", "fetch", "step"]
Outcome = Literal["ok", "busy", "locked", "error"]


@dataclass(frozen=True)
class QueryTiming:
    observe: Callable[[str, Phase, int, Outcome], None]
    step_batch_ns: int

    def report(self, query: str, phase: Phase, elapsed_ns: int, outcome: Outcome) -> None:
        try:
            self.observe(query, phase, elapsed_ns, outcome)
        except Exception:  # noqa: BLE001, S110 — logging must not surface another exception
            # An observer must not replace a SQLite error or spoil a success.
            pass


def _outcome(exc: BaseException) -> Outcome:
    if isinstance(exc, sqlite3.Error):
        # Extended SQLite codes put the primary result code in the low byte.
        code = getattr(exc, "sqlite_errorcode", 0)
        primary = code & 0xFF if isinstance(code, int) else 0
        if primary == sqlite3.SQLITE_BUSY:
            return "busy"
        if primary == sqlite3.SQLITE_LOCKED:
            return "locked"
    return "error"


def named_query(conn: sqlite3.Connection, query: str, operation: Operation, /, *args) -> sqlite3.Cursor:
    """Execute with a generated name (or a fixed internal operation name)."""
    if isinstance(conn, TimedConnection):
        return conn._query(query, operation, args)
    return getattr(conn, operation)(*args)


def _timed(timing: QueryTiming, query: str, phase: Phase, call, *args, **kwargs):
    started = monotonic_ns()
    try:
        result = call(*args, **kwargs)
    except BaseException as exc:
        timing.report(query, phase, monotonic_ns() - started, _outcome(exc))
        raise
    timing.report(query, phase, monotonic_ns() - started, "ok")
    return result


class TimedConnection(sqlite3.Connection):
    """A native connection with timing on default cursors and explicit commits."""

    timing: QueryTiming  # Bound by ConnectionBuilder before the first statement.

    def cursor(self, *args, **kwargs):
        if not args and not kwargs:
            return super().cursor(TimedCursor)
        return super().cursor(*args, **kwargs)

    def _query(self, query: str, operation: Operation, args: tuple) -> sqlite3.Cursor:
        return super().cursor(TimedCursor)._query(query, operation, args)

    def execute(self, sql, parameters=(), /):
        return self._query("statement", "execute", (sql, parameters))

    def executemany(self, sql, parameters, /):
        return self._query("batch", "executemany", (sql, parameters))

    def executescript(self, sql_script, /):
        return self._query("script", "executescript", (sql_script,))

    def commit(self):
        return _timed(self.timing, "commit", "execute", super().commit)

    def rollback(self):
        return _timed(self.timing, "rollback", "execute", super().rollback)

    def __exit__(self, *exc):
        return _timed(self.timing, "transaction_exit", "execute", super().__exit__, *exc)


class TimedCursor(sqlite3.Cursor):
    _name = "statement"
    _step_ns = 0

    @property
    def _timing(self) -> QueryTiming:
        return cast(TimedConnection, self.connection).timing

    def _query(self, name: str, operation: Operation, args: tuple) -> sqlite3.Cursor:
        self._flush_steps()
        self._name = name
        return _timed(self._timing, name, "execute", getattr(super(), operation), *args)

    def execute(self, sql, parameters=(), /):
        return self._query("statement", "execute", (sql, parameters))

    def executemany(self, sql, seq_of_parameters, /):
        return self._query("batch", "executemany", (sql, seq_of_parameters))

    def executescript(self, sql_script, /):
        return self._query("script", "executescript", (sql_script,))

    def fetchone(self):
        return _timed(self._timing, self._name, "fetch", super().fetchone)

    def fetchmany(self, *args, **kwargs):
        return _timed(self._timing, self._name, "fetch", super().fetchmany, *args, **kwargs)

    def fetchall(self):
        return _timed(self._timing, self._name, "fetch", super().fetchall)

    def __next__(self):
        started = monotonic_ns()
        try:
            row = super().__next__()
        except StopIteration:
            self._step_ns += monotonic_ns() - started
            self._flush_steps()
            raise
        except BaseException as exc:
            self._step_ns += monotonic_ns() - started
            self._flush_steps(_outcome(exc))
            raise
        self._step_ns += monotonic_ns() - started
        if self._step_ns >= self._timing.step_batch_ns:
            self._flush_steps()
        return row

    def _flush_steps(self, outcome: Outcome = "ok") -> None:
        elapsed_ns = self._step_ns
        self._step_ns = 0
        if elapsed_ns or outcome != "ok":
            self._timing.report(self._name, "step", elapsed_ns, outcome)

    def close(self):
        self._flush_steps()
        return super().close()
