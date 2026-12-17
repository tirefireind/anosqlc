"""End-to-end tests: compile a ``.sql`` fixture, exec it, drive a real DB.

These are the load-bearing tests — they prove the *generated* code is correct,
not just that the compiler runs. We compile to a source string, exec it into a
namespace, and exercise the sync ``Queries`` and async ``AsyncQueries`` classes
against in-memory SQLite (``sqlite3`` and ``aiosqlite``).
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import aiosqlite
import pytest
from anosqlc.codegen import Options
from anosqlc.compile import compile_texts
from anosqlc_migrate import AsyncMigrator, Migrator
from anosqlc_runtime import ConnectionBuilder, QueryTiming

FIXTURE = (Path(__file__).parent / "fixtures" / "reviews.sql").read_text()


def build(backend: str = "dataclass", frozen: bool = False, by_name: bool = False) -> dict:
    src = compile_texts([FIXTURE], Options(backend=backend, frozen=frozen, by_name=by_name, source="reviews.sql"))
    ns: dict = {}
    exec(compile(src, "<anosqlc:reviews>", "exec"), ns)  # noqa: S102 - generated, trusted
    return ns


@pytest.mark.parametrize("timed", [False, True])
def test_query_bind_cannot_shadow_timing_helper(timed):
    sql = (Path(__file__).parent / "fixtures" / "timing_bind.sql").read_text()
    src = compile_texts([sql], Options(source="timing_bind.sql"))
    ns: dict = {}
    exec(compile(src, "<anosqlc:timing_bind>", "exec"), ns)  # noqa: S102 - generated, trusted
    seen = []

    def observe(query, phase, elapsed_ns, outcome):
        seen.append((query, phase, outcome))

    timing = QueryTiming(observe, step_batch_ns=1) if timed else None
    with closing(ConnectionBuilder(":memory:", pragmas=(), timing=timing).open()) as conn:
        row = ns["Queries"](conn).lookup(named_query="first", _anosqlc_named_query="second")
    assert (row.bound_value, row.other_value) == ("first", "second")
    assert seen == ([("lookup", "execute", "ok"), ("lookup", "fetch", "ok")] if timed else [])


# A ``reviews`` table whose PHYSICAL column order is reversed from the declared
# schema (pr_number, head_sha, state, note) — the shape a legacy DB ends up with
# when columns were appended out-of-order by historical ALTERs. Column NAMES match
# the schema; only the position differs. `SELECT *` returns them in this order.
_REVERSED_REVIEWS = (
    "CREATE TABLE reviews ("
    "note TEXT, state TEXT NOT NULL, head_sha TEXT NOT NULL, pr_number INTEGER NOT NULL, "
    "PRIMARY KEY (pr_number, head_sha))"
)


def synced(ns: dict) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    ns["Queries"](conn).migrate()
    return conn


def test_migrate_is_ordered_and_idempotent():
    ns = build()
    q = ns["Queries"](sqlite3.connect(":memory:"))
    assert q.migrate() == [
        "migration_0001_create_dispatches",
        "migration_0002_create_reviews",
    ]
    assert q.migrate() == []  # second run applies nothing


def test_returning_reuses_table_struct():
    ns = build()
    q = ns["Queries"](synced(ns))
    rows = q.record_dispatch(pr_number=42, head_sha="abc", session_id="s1", dispatched_at=1.0)
    one = q.get_dispatch(pr_number=42, head_sha="abc")
    # INSERT ... RETURNING * and SELECT * resolve to the SAME shared struct.
    assert type(rows[0]) is ns["Dispatches"]
    assert type(one) is ns["Dispatches"]


def test_dot_and_ordinal_access_and_mutability():
    ns = build()  # default: non-frozen dataclass
    q = ns["Queries"](synced(ns))
    q.record_dispatch(pr_number=7, head_sha="h", session_id="old", dispatched_at=2.0)
    (row,) = q.list_dispatches(pr_number=7).fetchall()
    assert row.pr_number == 7  # dot access (the tentacles win, now static)
    row.session_id = "new"  # pull → mutate in place → (caller would upsert by id)
    assert row.session_id == "new"
    assert row.id == 1  # primary key retained on the struct


def test_computed_column_is_any_and_rowcount():
    ns = build()
    q = ns["Queries"](synced(ns))
    q.upsert_review(pr_number=1, head_sha="a", state="APPROVED", note=None)
    (r,) = q.count_by_state()
    assert r.state == "APPROVED" and r.n == 1  # count(*) AS n typed Any, value works
    q.record_dispatch(pr_number=9, head_sha="z", session_id="s", dispatched_at=0.0)
    rid = q.get_dispatch(pr_number=9, head_sha="z").id
    assert q.delete_dispatch(id=rid) == 1


def test_async_queries_shares_inert_structs():
    ns = build()

    async def go():
        async with aiosqlite.connect(":memory:") as ac:
            aq = ns["AsyncQueries"](ac)
            assert await aq.migrate() == [
                "migration_0001_create_dispatches",
                "migration_0002_create_reviews",
            ]
            assert await aq.migrate() == []
            rows = await aq.record_dispatch(pr_number=5, head_sha="h", session_id="s", dispatched_at=0.0)
            await ac.commit()
            assert type(rows[0]) is ns["Dispatches"]  # same struct as the sync path
            (got,) = await aq.list_dispatches(pr_number=5).fetchall()
            assert got.head_sha == "h"

    asyncio.run(go())


def test_namedtuple_backend_frozen_uses_make():
    ns = build(backend="namedtuple", frozen=True)
    q = ns["Queries"](synced(ns))
    q.record_dispatch(pr_number=3, head_sha="n", session_id="s", dispatched_at=0.0)
    (row,) = q.list_dispatches(pr_number=3).fetchall()
    assert row.pr_number == 3  # dot access
    assert row[1] == 3  # ordinal/tuple access (NamedTuple)
    assert isinstance(row, tuple)


def test_namedtuple_backend_requires_frozen():
    with pytest.raises(ValueError, match="immutable"):
        Options(backend="namedtuple", frozen=False)


def test_auto_crud_per_table():
    ns = build()
    q = ns["Queries"](synced(ns))
    # insert/get/update/delete generated from the dispatches table schema.
    rid = q.insert_dispatches(pr_number=1, head_sha="h", session_id="s", dispatched_at=1.0)
    assert q.get_dispatches(id=rid).pr_number == 1
    q.update_dispatches(pr_number=9, head_sha="h", session_id="s2", dispatched_at=1.0, id=rid)
    assert q.get_dispatches(id=rid).session_id == "s2"
    # upsert on the reviews composite PK.
    q.upsert_reviews(pr_number=2, head_sha="x", state="APPROVED", note=None)
    q.upsert_reviews(pr_number=2, head_sha="x", state="REQUEST_CHANGES", note="nit")
    assert q.get_reviews(pr_number=2, head_sha="x").state == "REQUEST_CHANGES"
    assert q.delete_dispatches(id=rid) == 1


def test_conflict_write_variants():
    ns = build()
    q = ns["Queries"](synced(ns))
    # insert_or_ignore: first-write-wins, rowcount tells you whether it took.
    assert q.insert_or_ignore_reviews(pr_number=1, head_sha="h", state="APPROVED", note=None) == 1
    assert q.insert_or_ignore_reviews(pr_number=1, head_sha="h", state="X", note="y") == 0
    assert q.get_reviews(pr_number=1, head_sha="h").state == "APPROVED"  # kept the first
    # replace: whole-row last-write-wins; only on natural-key tables.
    q.replace_reviews(pr_number=1, head_sha="h", state="REQUEST_CHANGES", note="z")
    assert q.get_reviews(pr_number=1, head_sha="h").state == "REQUEST_CHANGES"
    assert not hasattr(q, "replace_dispatches")  # rowid pk -> no OR REPLACE (id churn)
    # upsert on a non-PK unique index: keep the rowid, merge the rest (record-dispatch).
    rid = q.insert_dispatches(pr_number=5, head_sha="hh", session_id="s1", dispatched_at=1.0)
    q.upsert_dispatches_by_pr_number_head_sha(pr_number=5, head_sha="hh", session_id="s2", dispatched_at=2.0)
    row = q.get_dispatches(id=rid)
    assert row.id == rid and row.session_id == "s2" and row.dispatched_at == 2.0


def test_hand_written_query_overrides_auto_crud():
    # reviews.sql hand-writes `list-dispatches` (WHERE pr_number=...); the auto
    # list_dispatches must NOT shadow it — the hand version (with a param) wins.
    ns = build()
    q = ns["Queries"](synced(ns))
    q.insert_dispatches(pr_number=1, head_sha="a", session_id="s", dispatched_at=0.0)
    q.insert_dispatches(pr_number=2, head_sha="b", session_id="s", dispatched_at=0.0)
    assert len(q.list_dispatches(pr_number=1).fetchall()) == 1  # filtered = hand-written


def test_result_builder_streams_and_materialises():
    ns = build()
    q = ns["Queries"](synced(ns))
    for i in range(3):
        q.insert_dispatches(pr_number=i, head_sha="h", session_id="s", dispatched_at=0.0)
    res = q.list_reviews()
    assert type(res).__name__ == "Result"  # lazy: not executed yet (anosqlc_runtime.Result)
    q.upsert_reviews(pr_number=0, head_sha="h", state="APPROVED", note=None)
    assert len(q.list_reviews().fetchall()) == 1  # materialise
    assert [r.pr_number for r in q.list_dispatches(pr_number=1)] == [1]  # stream via __iter__


def test_transaction_commits_and_rolls_back():
    ns = build()
    q = ns["Queries"](synced(ns))
    with q.transaction() as tx:
        tx.insert_dispatches(pr_number=7, head_sha="a", session_id="s", dispatched_at=0.0)
        tx.insert_dispatches(pr_number=7, head_sha="b", session_id="s", dispatched_at=0.0)
    assert len(q.list_dispatches(pr_number=7).fetchall()) == 2  # committed
    with pytest.raises(RuntimeError):
        with q.transaction() as tx:
            tx.insert_dispatches(pr_number=8, head_sha="c", session_id="s", dispatched_at=0.0)
            raise RuntimeError("boom")
    assert q.list_dispatches(pr_number=8).fetchall() == []  # rolled back


def test_an_immediate_transaction_holds_the_write_lock_from_its_start(tmp_path):
    ns = build()
    path = tmp_path / "store.db"
    first, second = sqlite3.connect(path, timeout=0), sqlite3.connect(path, timeout=0)
    ns["Queries"](first).migrate()
    q = ns["Queries"](first)
    with q.transaction(mode="IMMEDIATE"):
        # No write has happened yet, but the lock is taken: another writer cannot begin.
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            second.execute("BEGIN IMMEDIATE")
    second.execute("BEGIN IMMEDIATE")  # Released on commit.
    second.execute("ROLLBACK")
    with pytest.raises(ValueError, match="DEFERRED, IMMEDIATE or EXCLUSIVE"):
        with q.transaction(mode="IMMEDIATE; DROP TABLE reviews"):
            pass


def test_builder_order_limit_offset():
    ns = build()
    q = ns["Queries"](synced(ns))
    for i in range(5):
        q.upsert_reviews(pr_number=i, head_sha=f"h{i}", state="APPROVED", note=None)
    # order_by desc + limit
    top2 = q.list_reviews().order_by("pr_number", desc=True).limit(2).fetchall()
    assert [r.pr_number for r in top2] == [4, 3]
    # limit + offset
    page = q.list_reviews().order_by("pr_number").limit(2).offset(1).fetchall()
    assert [r.pr_number for r in page] == [1, 2]
    # builder is immutable: transformers return a new builder, base is reusable
    base = q.list_reviews()
    assert len(base.limit(1).fetchall()) == 1
    assert len(base.fetchall()) == 5
    # order_by validates the column against the row struct (injection-safe)
    with pytest.raises(ValueError, match="unknown column"):
        q.list_reviews().order_by("pr_number; DROP TABLE reviews")


def test_builder_order_by_multiple_columns():
    ns = build()
    q = ns["Queries"](synced(ns))
    for pr, state in [(0, "A"), (2, "A"), (1, "B"), (3, "B")]:
        q.upsert_reviews(pr_number=pr, head_sha=f"h{pr}", state=state, note=None)
    # Chained order_by accumulates sort keys: state ASC, then pr_number DESC.
    res = q.list_reviews().order_by("state").order_by("pr_number", desc=True).fetchall()
    assert [(r.state, r.pr_number) for r in res] == [("A", 2), ("A", 0), ("B", 3), ("B", 1)]


def test_order_by_same_column_last_direction_wins():
    # Re-specifying a column's direction is well defined: the last order_by()
    # for that column wins (it keeps its first position as a sort key).
    ns = build()
    q = ns["Queries"](synced(ns))
    for pr in (0, 1, 2):
        q.upsert_reviews(pr_number=pr, head_sha=f"h{pr}", state="A", note=None)
    asc = q.list_reviews().order_by("pr_number").order_by("pr_number", desc=True).fetchall()
    assert [r.pr_number for r in asc] == [2, 1, 0]  # last wins -> DESC
    flip = q.list_reviews().order_by("pr_number", desc=True).order_by("pr_number", desc=False).fetchall()
    assert [r.pr_number for r in flip] == [0, 1, 2]  # last wins -> ASC


def test_builder_filter():
    ns = build()
    q = ns["Queries"](synced(ns))
    for i in range(6):
        q.upsert_reviews(
            pr_number=i,
            head_sha=f"h{i}",
            state=("APPROVED" if i % 2 else "REQUEST_CHANGES"),
            note=(None if i < 3 else "n"),
        )
    pr = lambda rows: sorted(r.pr_number for r in rows)  # noqa: E731
    # kwargs sugar = eq
    assert pr(q.list_reviews().filter(state="APPROVED").fetchall()) == [1, 3, 5]
    # in (positional + mode)
    assert pr(q.list_reviews().filter("pr_number", [0, 2, 4], mode="in").fetchall()) == [0, 2, 4]
    # AND-combined with a comparison, then order
    res = q.list_reviews().filter(state="APPROVED").filter("pr_number", 2, mode="gt").order_by("pr_number")
    assert [r.pr_number for r in res.fetchall()] == [3, 5]
    # None maps to IS NULL / IS NOT NULL
    assert pr(q.list_reviews().filter(note=None).fetchall()) == [0, 1, 2]
    assert pr(q.list_reviews().filter("note", None, mode="neq").fetchall()) == [3, 4, 5]
    # empty IN matches nothing; the column + mode are validated
    assert q.list_reviews().filter("pr_number", [], mode="in").fetchall() == []
    with pytest.raises(ValueError, match="unknown column"):
        q.list_reviews().filter(nope=1)
    with pytest.raises(ValueError, match="unknown filter mode"):
        q.list_reviews().filter("state", "x", mode="like")
    # immutable: filtering returns a new builder
    base = q.list_reviews()
    assert len(base.filter(state="APPROVED").fetchall()) == 3
    assert len(base.fetchall()) == 6


def test_builder_filter_in():
    ns = build()
    q = ns["Queries"](synced(ns))
    # reviews PK is (pr_number, head_sha); seed distinct rows to filter as tuples.
    for pr in range(4):
        q.upsert_reviews(pr_number=pr, head_sha=f"h{pr}", state="OPEN", note=None)
    keys = lambda rows: sorted((r.pr_number, r.head_sha) for r in rows)  # noqa: E731
    # multi-column IN: only the exact (pr_number, head_sha) pairs match
    got = q.list_reviews().filter_in(("pr_number", "head_sha"), [(0, "h0"), (2, "h2")]).fetchall()
    assert keys(got) == [(0, "h0"), (2, "h2")]
    # a pair that isn't a real row matches nothing (it's a tuple, not an OR of columns)
    assert q.list_reviews().filter_in(("pr_number", "head_sha"), [(0, "h2")]).fetchall() == []
    # NOT IN via negate=True
    got = q.list_reviews().filter_in(("pr_number", "head_sha"), [(0, "h0"), (1, "h1")], negate=True).fetchall()
    assert keys(got) == [(2, "h2"), (3, "h3")]
    # empty membership matches nothing (everything, negated) — mirrors scalar `in`
    assert q.list_reviews().filter_in(("pr_number", "head_sha"), []).fetchall() == []
    assert len(q.list_reviews().filter_in(("pr_number",), [], negate=True).fetchall()) == 4
    # single-column form works too
    assert keys(q.list_reviews().filter_in(("pr_number",), [(1,), (3,)]).fetchall()) == [(1, "h1"), (3, "h3")]
    # composes (AND) with scalar filters and order
    res = q.list_reviews().filter(state="OPEN").filter_in(("pr_number",), [(0,), (2,)]).order_by("pr_number")
    assert [r.pr_number for r in res.fetchall()] == [0, 2]
    # every column is validated against the row struct (injection-safe)
    with pytest.raises(ValueError, match="unknown column"):
        q.list_reviews().filter_in(("pr_number; DROP TABLE reviews",), [(1,)])
    # each row must match the column arity
    with pytest.raises(ValueError, match="does not match"):
        q.list_reviews().filter_in(("pr_number", "head_sha"), [(1,)])
    with pytest.raises(TypeError, match="at least one column"):
        q.list_reviews().filter_in((), [])
    # immutable: filtering returns a new builder, base is unchanged
    base = q.list_reviews()
    assert len(base.filter_in(("pr_number",), [(0,)]).fetchall()) == 1
    assert len(base.fetchall()) == 4


def test_async_builder_filter_in():
    ns = build()

    async def go():
        async with aiosqlite.connect(":memory:", isolation_level=None) as ac:
            aq = ns["AsyncQueries"](ac)
            await aq.migrate()
            for pr in range(3):
                await aq.upsert_reviews(pr_number=pr, head_sha=f"h{pr}", state="OPEN", note=None)
            got = await aq.list_reviews().filter_in(("pr_number", "head_sha"), [(0, "h0"), (2, "h2")]).fetchall()
            assert sorted(r.pr_number for r in got) == [0, 2]
            neg = await aq.list_reviews().filter_in(("pr_number",), [(1,)], negate=True).fetchall()
            assert sorted(r.pr_number for r in neg) == [0, 2]

    asyncio.run(go())


def test_by_name_maps_by_column_not_position():
    # by_name mode keys each struct field off its column name, so a live table
    # whose physical column order differs from the declared schema still maps
    # correctly — the whole point for adopting anosqlc into a legacy DB.
    ns = build(by_name=True)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row  # name-accessible rows are required by by_name
    conn.execute(_REVERSED_REVIEWS)
    q = ns["Queries"](conn)
    q.upsert_reviews(pr_number=7, head_sha="h7", state="APPROVED", note="hi")  # named binds: order-free
    (row,) = q.list_reviews().fetchall()  # SELECT * -> physical (reversed) order
    assert (row.pr_number, row.head_sha, row.state, row.note) == (7, "h7", "APPROVED", "hi")
    assert isinstance(row.pr_number, int)  # positional would have mapped "hi" here
    # SELECT_ONE and RETURNING_* rows go through the same construct macro, so they
    # are name-mapped by the same code path this asserts.


def test_positional_scrambles_reordered_columns():
    # The characterization contrast: the DEFAULT positional backend mis-assigns on
    # the same reversed table (declared field order vs reversed row order) — this is
    # exactly the hazard by_name fixes for legacy DBs.
    ns = build()  # positional (default)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(_REVERSED_REVIEWS)
    q = ns["Queries"](conn)
    q.upsert_reviews(pr_number=7, head_sha="h7", state="APPROVED", note="hi")
    (row,) = q.list_reviews().fetchall()
    assert row.pr_number == "hi"  # first struct field gets the first physical column ("note")


def test_async_by_name_maps_by_column():
    ns = build(by_name=True)

    async def go():
        async with aiosqlite.connect(":memory:", isolation_level=None) as ac:
            ac.row_factory = aiosqlite.Row
            await ac.execute(_REVERSED_REVIEWS)
            aq = ns["AsyncQueries"](ac)
            await aq.upsert_reviews(pr_number=3, head_sha="h3", state="OPEN", note=None)
            (row,) = await aq.list_reviews().fetchall()
            assert (row.pr_number, row.head_sha, row.state, row.note) == (3, "h3", "OPEN", None)

    asyncio.run(go())


def test_async_transaction_and_streaming():
    ns = build()

    async def go():
        async with aiosqlite.connect(":memory:", isolation_level=None) as ac:
            aq = ns["AsyncQueries"](ac)
            await aq.migrate()
            async with aq.transaction() as tx:
                await tx.insert_dispatches(pr_number=5, head_sha="h", session_id="s", dispatched_at=0.0)
            assert len(await aq.list_dispatches(pr_number=5).fetchall()) == 1
            assert [r.pr_number async for r in aq.list_dispatches(pr_number=5)] == [5]

    asyncio.run(go())


def test_schema_constant_is_reconcilable_ddl():
    # The emitted SCHEMA is the end-state CREATE DDL, IF NOT EXISTS-injected so it
    # is safe to apply to an already-populated DB (that's what reconcile does).
    ns = build()
    schema = ns["SCHEMA"]
    assert "CREATE TABLE IF NOT EXISTS dispatches" in schema
    assert "CREATE TABLE IF NOT EXISTS reviews" in schema
    assert "CREATE UNIQUE INDEX IF NOT EXISTS dispatches_pr_head" in schema
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema)
    conn.executescript(schema)  # idempotent: re-applying the declared schema no-ops
    cols = {r[1] for r in conn.execute('PRAGMA table_info("dispatches")')}
    assert {"id", "pr_number", "head_sha", "session_id", "dispatched_at"} <= cols


def test_connect_factory_with_migrator_reconciles_fresh_db():
    # The generated connect() factory wires ConnectionBuilder + open-time hooks.
    # Passing a Migrator(SCHEMA) reconciles a brand-new DB on open — no .migrate().
    ns = build()
    q = ns["connect"](":memory:", hooks=[Migrator(ns["SCHEMA"])])
    assert type(q) is ns["Queries"]
    q.record_dispatch(pr_number=1, head_sha="h", session_id="s", dispatched_at=1.0)
    (row,) = q.list_dispatches(pr_number=1).fetchall()
    assert row.pr_number == 1  # schema was reconciled by the factory hook


def test_async_connect_factory_with_migrator():
    ns = build()

    async def go():
        aq = await ns["connect_async"](":memory:", hooks=[AsyncMigrator(ns["SCHEMA"])])
        assert type(aq) is ns["AsyncQueries"]
        await aq.record_dispatch(pr_number=2, head_sha="h", session_id="s", dispatched_at=1.0)
        await aq._conn.commit()
        (row,) = await aq.list_dispatches(pr_number=2).fetchall()
        assert row.pr_number == 2
        await aq._conn.close()

    asyncio.run(go())
