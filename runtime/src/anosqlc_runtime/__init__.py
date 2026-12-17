"""anosqlc-runtime — constant base/connection machinery for compiled stores.

The non-generated code an anosqlc driver leans on: the connection builders and
the open-time **hook** protocol. It lives here (not re-emitted into every
generated module) so constant code is shared, not regenerated. The migration
system (reconcile + datamods + the ``Migrator`` hook) is a separate package,
``anosqlc_migrate``, that plugs in via :meth:`ConnectionBuilder.with_hooks`.

Deliberate package facade; implementation in the private sibling modules.
"""

from __future__ import annotations

from anosqlc_runtime.connection import (
    DEFAULT_PRAGMAS,
    AsyncConnectionBuilder,
    AsyncHook,
    ConnectionBuilder,
    Hook,
)
from anosqlc_runtime.results import AsyncResult, Result
from anosqlc_runtime.timing import QueryTiming, named_query

__all__ = [
    "DEFAULT_PRAGMAS",
    "AsyncConnectionBuilder",
    "AsyncHook",
    "AsyncResult",
    "ConnectionBuilder",
    "Hook",
    "QueryTiming",
    "Result",
    "named_query",
]
