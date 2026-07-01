"""The migrator: an open-time hook that reconciles schema, then runs datamods.

``ConnectionBuilder(path).with_hooks(Migrator(SCHEMA, datamods=pkg)).open()`` — on
open it brings the live DB up to ``SCHEMA`` additively, then applies any pending
datamods. ``SCHEMA`` is the declared schema embedded by anosqlc codegen; the
datamods are the app's own ``datamods/`` package (or any iterable of datamods).
"""

from __future__ import annotations

from anosqlc_migrate.datamods import discover, run_datamods, run_datamods_async
from anosqlc_migrate.reconcile import reconcile, reconcile_async


def _as_datamods(datamods):
    # Accept a datamods *package* (discover its modules) or an explicit iterable.
    return discover(datamods) if hasattr(datamods, "__path__") else list(datamods)


class Migrator:
    """Sync ``on_open`` hook: reconcile then run datamods."""

    def __init__(self, schema: str, datamods=()):
        self._schema = schema
        self._datamods = _as_datamods(datamods)

    def on_open(self, conn) -> None:
        reconcile(conn, self._schema)
        run_datamods(conn, self._datamods)


class AsyncMigrator:
    """Async ``on_open`` hook: reconcile then run datamods over aiosqlite."""

    def __init__(self, schema: str, datamods=()):
        self._schema = schema
        self._datamods = _as_datamods(datamods)

    async def on_open(self, conn) -> None:
        await reconcile_async(conn, self._schema)
        await run_datamods_async(conn, self._datamods)
