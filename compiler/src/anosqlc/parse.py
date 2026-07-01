"""Parse ``.sql`` files in the anosql ``-- name:`` dialect into raw query defs.

This is a focused port of ``anosql.core.load_methods`` (vendored at
``projects/anosql``): split on ``-- name:`` markers, decode the operator suffix,
peel docstring comment lines off the body, normalise the SQL, and pull out the
ordered ``:bind`` parameters. It intentionally does *not* resolve types or touch
a database — that is :mod:`anosqlc.resolve`'s job.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from anosqlc.model import Op, op_from_name, snake

#: Splits a file into per-query chunks on the ``-- name:`` marker.
_NAME_MARKER = re.compile(r"--\s*name\s*:\s*")
#: A pure docstring comment line (``-- some text``), captured group is the text.
_DOC_LINE = re.compile(r"^\s*--\s?(.*)$")
#: A single-quoted SQL string literal (with ``''`` escapes), so we can blank
#: literals out before scanning for ``:params`` (avoids matching ``'12:30'``).
_STRING_LIT = re.compile(r"'(?:[^']|'')*'")
#: A ``:name`` bind parameter, not preceded by ``:`` (so ``::cast`` is ignored).
_BIND = re.compile(r"(?<![:\w]):([a-zA-Z_]\w*)")
#: Inline ``-- ...`` comment to end of line.
_INLINE_COMMENT = re.compile(r"--[^\n]*")


class RawQuery(NamedTuple):
    name: str  # snake_case identifier
    op: Op
    doc: str
    sql: str  # normalised, single-line body
    param_names: tuple[str, ...]  # ordered, de-duplicated


def _normalise_sql(sql: str) -> str:
    """Strip comments and collapse irrelevant whitespace (per anosql's adapter).

    Produces a single-line, copy/paste-friendly statement. Caveat (inherited):
    a table or alias containing significant whitespace would be mangled; none of
    ours do.
    """
    sql = _INLINE_COMMENT.sub("", sql)
    sql = re.sub(r"\s+", " ", sql)
    sql = re.sub(r"\(\s+", "(", sql)
    sql = re.sub(r"\s+\)", ")", sql)
    sql = re.sub(r"\s+,", ",", sql)
    sql = re.sub(r"\s+;", ";", sql)
    return sql.strip()


def _extract_params(sql: str) -> tuple[str, ...]:
    """Ordered, de-duplicated ``:bind`` parameter names, ignoring string literals."""
    scannable = _STRING_LIT.sub("''", sql)
    seen: dict[str, None] = {}
    for m in _BIND.finditer(scannable):
        seen.setdefault(m.group(1), None)
    return tuple(seen)


def _parse_one(chunk: str) -> RawQuery:
    lines = chunk.strip().splitlines()
    raw_name = lines[0].strip()
    name_part, op = op_from_name(raw_name)
    name = snake(name_part)
    if not name:
        raise ValueError(f"query name must yield a valid identifier, got {raw_name!r}")

    doc_lines: list[str] = []
    body_lines: list[str] = []
    for line in lines[1:]:
        m = _DOC_LINE.match(line)
        if m:
            doc_lines.append(m.group(1))
        else:
            body_lines.append(line)

    sql = _normalise_sql("\n".join(body_lines))
    return RawQuery(
        name=name,
        op=op,
        doc="\n".join(doc_lines).strip(),
        sql=sql,
        param_names=_extract_params(sql),
    )


def parse_sql(text: str) -> list[RawQuery]:
    """Parse all named queries out of one ``.sql`` text.

    Splitting on the ``-- name:`` marker always yields the file preamble (any
    leading comment) as the first segment; it is never a query, so it is
    dropped. A file with no markers yields no queries.
    """
    out: list[RawQuery] = []
    for chunk in _NAME_MARKER.split(text)[1:]:
        if chunk.strip():
            out.append(_parse_one(chunk))
    return out


def parse_files(texts: list[str]) -> list[RawQuery]:
    """Parse and concatenate queries from several ``.sql`` texts, in order."""
    out: list[RawQuery] = []
    for text in texts:
        out.extend(parse_sql(text))
    return out
