"""anosqlc CLI — compile ``.sql`` query files into a typed Python driver module.

    anosqlc --out driver.py queries.sql [more.sql ...]
    anosqlc --backend namedtuple --frozen --out driver.py queries/

A directory argument is expanded to its ``*.sql`` files in sorted order. The
Bazel ``anosqlc_library`` rule (//tools/anosqlc) wraps this for the build graph.
"""

from __future__ import annotations

import argparse
import glob
import os
import sys

from anosqlc.codegen import Options
from anosqlc.compile import compile_paths


def _expand(inputs: list[str]) -> list[str]:
    paths: list[str] = []
    for item in inputs:
        if os.path.isdir(item):
            paths.extend(sorted(glob.glob(os.path.join(item, "**", "*.sql"), recursive=True)))
        else:
            paths.append(item)
    return paths


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="anosqlc", description=__doc__)
    ap.add_argument("inputs", nargs="+", help=".sql files or directories of them")
    ap.add_argument("-o", "--out", help="output .py path (default: stdout)")
    ap.add_argument("--backend", default="dataclass", choices=("dataclass", "namedtuple"))
    ap.add_argument("--frozen", action="store_true", help="emit immutable (frozen) records")
    ap.add_argument("--dialect", default="sqlite3", choices=("sqlite3",))
    ap.add_argument("--driver", default="sqlite3", choices=("sqlite3",))
    ap.add_argument(
        "--no-crud",
        dest="crud",
        action="store_false",
        help="do not auto-generate CRUD per table (on by default)",
    )
    ap.add_argument(
        "--by-name",
        action="store_true",
        help="map rows to structs by column name, not position (order-robust for legacy "
        "DBs; requires a name-accessible row factory like sqlite3.Row / aiosqlite.Row)",
    )
    ap.add_argument("--module-doc", default=None, help="docstring for the generated module")
    args = ap.parse_args(argv)

    paths = _expand(args.inputs)
    if not paths:
        ap.error("no .sql inputs found")

    opts = Options(
        backend=args.backend,
        frozen=args.frozen,
        dialect=args.dialect,
        driver=args.driver,
        crud=args.crud,
        by_name=args.by_name,
        source=", ".join(os.path.basename(p) for p in paths),
        **({"module_doc": args.module_doc} if args.module_doc else {}),
    )
    source = compile_paths(paths, opts)

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fp:
            fp.write(source)
    else:
        sys.stdout.write(source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
