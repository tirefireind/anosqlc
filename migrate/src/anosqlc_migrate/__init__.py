"""anosqlc-migrate — schema reconciliation + the datamod ledger.

The migration system for anosqlc-compiled stores, kept separate from both the
compiler (codegen) and the connection runtime:

  - :func:`reconcile` brings a live DB up to the declared schema *additively*,
    refusing anything destructive;
  - the datamod ledger (:func:`run_datamods`) runs ordered, run-once, guarded,
    raw-SQL data/destructive-schema steps;
  - :class:`Migrator` is an open-time hook that does both — plug it into
    ``anosqlc_runtime.ConnectionBuilder.with_hooks(...)``.

Deliberate package facade; implementation in the private sibling modules.
"""

from __future__ import annotations

from anosqlc_migrate.datamods import (
    AsyncDatamod,
    Datamod,
    discover,
    run_datamods,
    run_datamods_async,
)
from anosqlc_migrate.migrator import AsyncMigrator, Migrator
from anosqlc_migrate.reconcile import ReconcileError, reconcile, reconcile_async

__all__ = [
    "AsyncDatamod",
    "AsyncMigrator",
    "Datamod",
    "Migrator",
    "ReconcileError",
    "discover",
    "reconcile",
    "reconcile_async",
    "run_datamods",
    "run_datamods_async",
]
