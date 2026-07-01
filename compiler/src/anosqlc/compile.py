"""Top-level compile pipeline: ``.sql`` text → generated Python driver source."""

from __future__ import annotations

from anosqlc.codegen import Options, emit
from anosqlc.dialect import get_dialect
from anosqlc.model import Module
from anosqlc.parse import parse_files
from anosqlc.resolve import resolve


def compile_texts(texts: list[str], opts: Options) -> str:
    """Compile one or more ``.sql`` texts into a generated module source string."""
    raws = parse_files(texts)
    dialect = get_dialect(opts.dialect)
    module: Module = resolve(raws, dialect, crud=opts.crud)
    return emit(module, opts)


def compile_paths(paths: list[str], opts: Options) -> str:
    """Compile ``.sql`` files (read in the given order) into module source."""
    texts = []
    for p in paths:
        with open(p, encoding="utf-8") as fp:
            texts.append(fp.read())
    return compile_texts(texts, opts)
