"""The datamod ledger: ordered, run-once, guarded data/destructive-schema steps.

A datamod is the imperative half of migration — the data transforms and the
non-additive schema (drops) the reconciler refuses to guess. Each is a leaf with
**no anosqlc/codegen dependency** (raw SQL on a raw connection), because it lives
at a different point in schema-time than the generated structs and must see the
table as it actually is.

A datamod is ``(name, should_run, apply)``:
  - ordered + run-once by ``name`` (first-wins; editing an applied one doesn't
    re-run it — write a new one instead);
  - ``should_run(conn)`` is a guard over the *live* schema/data ("is there work
    here?"), so a fresh DB (already at the end-state) skips it and the ledger
    stays prunable;
  - ``apply(conn)`` is the transform — and the author's responsibility to make
    idempotent/resumable (batched, re-entrant), since the framework only
    guarantees run-once-by-name, not crash-atomicity of arbitrary SQL.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Protocol, runtime_checkable

_LEDGER = "anosqlc_datamod"
_CREATE_LEDGER = f"CREATE TABLE IF NOT EXISTS {_LEDGER} (name TEXT PRIMARY KEY NOT NULL, applied_at TEXT NOT NULL)"
_RECORD = f"INSERT INTO {_LEDGER} (name, applied_at) VALUES (?, datetime('now'))"
_LIST = f"SELECT name FROM {_LEDGER}"


@runtime_checkable
class Datamod(Protocol):
    name: str

    def should_run(self, conn) -> bool: ...

    def apply(self, conn) -> None: ...


@runtime_checkable
class AsyncDatamod(Protocol):
    name: str

    async def should_run(self, conn) -> bool: ...

    async def apply(self, conn) -> None: ...


class _ModuleDatamod:
    """Adapts a ``datamods/NNNN_name.py`` module (``should_run``/``apply``
    functions, name from the filename) to the Datamod protocol."""

    def __init__(self, module) -> None:
        self.name = getattr(module, "NAME", module.__name__.rsplit(".", 1)[-1])
        self._mod = module

    def should_run(self, conn):
        return self._mod.should_run(conn)

    def apply(self, conn):
        return self._mod.apply(conn)


def discover(package) -> list[_ModuleDatamod]:
    """Wrap every non-dunder submodule of ``package`` as a datamod, name-ordered."""
    mods = []
    for info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
        if info.name.rsplit(".", 1)[-1].startswith("_"):
            continue
        mods.append(_ModuleDatamod(importlib.import_module(info.name)))
    return sorted(mods, key=lambda d: d.name)


def run_datamods(conn, datamods) -> list[str]:
    """Run pending datamods (sync) in name order; return the names applied."""
    conn.execute(_CREATE_LEDGER)
    done = {r[0] for r in conn.execute(_LIST).fetchall()}
    applied = []
    for dm in sorted(datamods, key=lambda d: d.name):
        if dm.name in done or not dm.should_run(conn):
            continue
        dm.apply(conn)
        conn.execute(_RECORD, (dm.name,))
        conn.commit()
        applied.append(dm.name)
    return applied


async def run_datamods_async(conn, datamods) -> list[str]:
    """Run pending datamods (async) in name order; return the names applied."""
    await conn.execute(_CREATE_LEDGER)
    done = {r[0] for r in await (await conn.execute(_LIST)).fetchall()}
    applied = []
    for dm in sorted(datamods, key=lambda d: d.name):
        if dm.name in done or not await dm.should_run(conn):
            continue
        await dm.apply(conn)
        await conn.execute(_RECORD, (dm.name,))
        await conn.commit()
        applied.append(dm.name)
    return applied
