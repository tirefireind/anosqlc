"""Unit tests for the ``-- name:`` parser."""

from __future__ import annotations

from anosqlc.model import Op
from anosqlc.parse import parse_sql


def test_operator_suffixes():
    text = """
    -- name: plain-select
    SELECT 1;

    -- name: one-row?
    SELECT 1;

    -- name: do-modify!
    DELETE FROM t WHERE id = :id;

    -- name: do-returning<!
    INSERT INTO t (a) VALUES (:a) RETURNING *;

    -- name: do-many*!
    INSERT INTO t (a) VALUES (:a);

    -- name: a-script#
    CREATE TABLE t (a INT);
    """
    ops = {q.name: q.op for q in parse_sql(text)}
    assert ops == {
        "plain_select": Op.SELECT,
        "one_row": Op.SELECT_ONE,
        "do_modify": Op.MODIFY,
        "do_returning": Op.INSERT_RETURNING,
        "do_many": Op.MODIFY_MANY,
        "a_script": Op.SCRIPT,
    }


def test_param_extraction_is_ordered_and_deduped():
    (q,) = parse_sql(
        """
        -- name: q
        SELECT * FROM t WHERE a = :alpha AND b = :beta OR a = :alpha;
        """
    )
    assert q.param_names == ("alpha", "beta")


def test_string_literals_do_not_yield_params():
    # ':30' inside a time literal must not be read as a bind parameter.
    (q,) = parse_sql(
        """
        -- name: q
        SELECT * FROM t WHERE name = ':not_a_param' AND clock = '12:30' AND id = :real;
        """
    )
    assert q.param_names == ("real",)


def test_leading_file_comment_is_not_a_query():
    # A file preamble before the first ``-- name:`` must not become a query.
    qs = parse_sql(
        """
        -- This file is the SQL surface.
        -- See store.py for what each table means.

        -- name: get-thing?
        SELECT * FROM t WHERE id = :id;
        """
    )
    assert [q.name for q in qs] == ["get_thing"]


def test_docstring_lines_are_collected():
    (q,) = parse_sql(
        """
        -- name: q
        -- First line.
        -- Second line.
        SELECT 1;
        """
    )
    assert q.doc == "First line.\nSecond line."
    assert "name" not in q.sql.lower() or "--" not in q.sql  # comments stripped from body
