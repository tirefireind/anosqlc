# Anosqlc

A SQL-to-Python query compiler — the data-**un**model.

`anosql` loads `-- name:` query files into a dynamic, untyped registry at runtime.
`anosqlc` (the `c` is for *compiler*) takes the same `.sql` files and emits, ahead
of time, an inert, fully-typed Python driver module: schema structs, typed query
methods, the declarative schema, and connection factories. No metaclasses, no lazy
attribute magic, no ORM — the generated file is plain code you can read, and your
type checker sees every row shape and every bind parameter statically. It exists to
retire the `sqlite3.connect` + hand-written-dataclass-per-`SELECT` boilerplate that
accretes in every small store.

## Relationship to `anosql` / `anosql-migrations`

- [`projects/anosql`](../anosql) is a vendored copy of the classic dynamic-runtime
  library. anosqlc borrows its `-- name:` dialect — `parse.py` is a focused port of
  `anosql.core.load_methods` — but *compiles* the specs instead of interpreting them.
- [`projects/anosql-migrations`](../anosql-migrations) is the older runtime migration
  helper. anosqlc's `migrate` component (reconcile + datamod ledger) supersedes it.

## Components

Three peer packages, each its own uv workspace member and Bazel target:

| Package | Import | Role | Deps |
|---------|--------|------|------|
| `compiler/` | `anosqlc` | The compiler + `anosqlc` CLI. `.sql` → generated `.py`. | `jinja2` |
| `runtime/` | `anosqlc_runtime` | Constant machinery the generated code imports: connection builders + lazy result builders. | `aiosqlite` |
| `migrate/` | `anosqlc_migrate` | Schema reconciliation + the datamod ledger + the `Migrator` open-time hook. | — (stdlib / aiosqlite) |

The generated module imports **only** `anosqlc_runtime`; the compiler is a build-time
tool and is not a runtime dependency of consumers. `anosqlc_migrate` is opt-in.

## How it works

The compiler is a straight pipeline (`compile.py`): `parse → resolve → codegen`.

1. **`parse.py`** — split each file on the `-- name:` marker, decode the operator
   suffix, peel `-- ...` docstring lines off the body, normalise the SQL to one line,
   and extract the ordered `:bind` parameters. Pure text; no database, no types.
2. **`resolve.py`** — the interesting stage. *Migrations are the schema*: the
   `migration_*#` scripts are applied to an ephemeral `:memory:` SQLite database, its
   tables are introspected (`PRAGMA table_info` / `index_list`) into shared structs,
   and every query's output columns and parameter types are resolved **against that
   real schema**. A query whose output column tuple exactly matches a table's reuses
   that table's struct — so `SELECT *` and `INSERT ... RETURNING *` share one inert
   type (the orm-lite win). Columns from expressions or joins that don't map to a
   single schema column are typed `Any`.
3. **`codegen.py` + `templates/*.j2`** — flatten the resolved IR into a render context
   and drive jinja2. Layout decisions (class shape, sync vs async) live in the
   templates (loaded as package resources), not in Python string-formatting.

### Recovering a query's row type — "the games"

To learn a `SELECT`'s columns without running it, the SQLite dialect wraps the body as
a zero-row subquery and binds every parameter to `NULL`:

```sql
SELECT * FROM ( <query body> ) WHERE 0
```

`cursor.description` then yields the output column names, and preparing the statement
against the live schema **is** the compile-time schema check: a reference to a missing
column or table raises `SchemaError` at compile time rather than at runtime.

### The `-- name:` dialect

The name suffix (inherited from anosql/aiosql) selects the operation and return shape:

| Suffix | Op | Generated return |
|--------|----|------------------|
| *(none)* | `SELECT` | `Result[Row]` — a lazy builder over `list[Row]` |
| `?` | `SELECT_ONE` | `Row \| None` |
| `!` | `MODIFY` | `int` (rowcount) |
| `<!` | `INSERT_RETURNING` | `list[Row]` (with `RETURNING`) / `int` (lastrowid otherwise) |
| `*!` | `MODIFY_MANY` | `int` (via `executemany`) |
| `#` | `SCRIPT` | `None` — used for `migration_*` blocks |

Parameters keep the `:name` colon syntax. Names are `snake_case`d for identifiers and
`PascalCase`d for struct classes.

## What gets generated

Given a spec like:

```sql
-- name: migration_0001_create_dispatches#
CREATE TABLE dispatches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    dispatched_at REAL NOT NULL
);
CREATE UNIQUE INDEX dispatches_pr_head ON dispatches (pr_number, head_sha);

-- name: list-dispatches
-- All dispatches for a PR, newest first.
SELECT * FROM dispatches WHERE pr_number = :pr_number ORDER BY dispatched_at DESC;

-- name: record-dispatch<!
INSERT INTO dispatches (pr_number, head_sha, dispatched_at)
VALUES (:pr_number, :head_sha, :dispatched_at) RETURNING *;
```

the compiler emits a self-contained module carrying:

- **Inert row structs** — one per table (`Dispatches`), shared by `SELECT *` and
  `RETURNING *`, plus a distinct `*Row` struct per projection that doesn't match a
  table. The backend is a `@dataclass(slots=True)` by default, or a `NamedTuple`.
- **`Queries(conn)` and `AsyncQueries(aconn)`** — connection-bound handles with one
  typed method per query. Keyword-only params, typed from the schema; both classes
  share the same module-level structs. Each also carries `transaction()`
  (`with q.transaction() as tx:` / `async with`; BEGIN/COMMIT/ROLLBACK, robust to both
  autocommit and legacy isolation mode).
- **`SCHEMA: str`** — the canonical end-state `CREATE` DDL read back from the migrated
  schema, with `IF NOT EXISTS` injected after each `CREATE ...` so it is safe to
  `executescript` against an already-populated database. This is the reconcile target.
- **`connect()` / `connect_async()`** factories — `Queries(ConnectionBuilder(path)
  .with_hooks(*hooks).open())`, so a caller can open a wired handle in one call.

### Auto-CRUD

Because the schema (columns + primary key + unique indexes) is fully known, anosqlc
derives the predictable per-table queries so you only hand-write the *interesting*
ones. For each table (`<t>` = the snake-cased name):

| Generated | Kind | Notes |
|-----------|------|-------|
| `list_<t>` | `SELECT` | streaming result builder (emitted for views / pk-less tables too) |
| `get_<t>` | `SELECT_ONE` | by primary key |
| `insert_<t>` | `INSERT` | returns the new rowid |
| `update_<t>` | `MODIFY` | sets the non-key columns by pk |
| `delete_<t>` | `MODIFY` | by primary key |
| `upsert_<t>` | `MODIFY` | `ON CONFLICT (pk) DO UPDATE` |
| `insert_or_ignore_<t>` | `MODIFY` | first-write-wins; rowcount tells you if it took |
| `replace_<t>` | `MODIFY` | whole-row `OR REPLACE`; **natural-key tables only** |
| `upsert_<t>_by_<cols>` | `MODIFY` | one per non-PK `UNIQUE` index |

Key rules, each with a reason:

- **A hand-written query whose name collides with a generated one wins.** That is how
  you override a default — just write the query.
- **`insert_<t>` omits only an `AUTOINCREMENT` primary key** (detected off the DDL, not
  `PRAGMA`); a *natural* `INTEGER PRIMARY KEY` (a PR number, a comment id) is supplied
  like any other column.
- **`replace_<t>` is skipped for an `AUTOINCREMENT` pk**, because `OR REPLACE` is
  delete-then-insert and would churn the rowid (and re-fire triggers).
- Only mechanical "use the incoming row" writes are generated. Computed merges
  (`count = count + excluded.count`, `max(...)`, `coalesce(...)`) stay hand-written.

### The lazy result builder

A plain `SELECT` method returns a `Result` / `AsyncResult` (from `anosqlc_runtime`,
imported not re-emitted) bound to the connection and row mapper. Nothing runs until you
iterate (stream row-by-row) or call `.fetchall()` / `.fetchone()`:

```python
q.list_reviews().filter(state="APPROVED").order_by("pr_number", desc=True).limit(20).fetchall()
```

`.filter()` / `.order_by()` / `.limit()` / `.offset()` each return a **new** builder
(the base is reusable), composing onto the query as a subquery wrapper so they stay
valid even when the base already has its own `WHERE` / `ORDER BY` / `LIMIT`. Filter and
order columns are validated against the row's fields at call time, so the only thing
interpolated into SQL is a fixed operator token — every value is a bound parameter, and
`.order_by("id; DROP TABLE ...")` raises rather than injects. `.filter()` supports
`col=value` eq-sugar and `.filter(col, value, mode=eq|neq|in|notin|lt|le|gt|ge)`;
`None` maps to `IS NULL` / `IS NOT NULL`. Side-effecting queries stay eager.

## Migrations: reconcile, not a version ladder

The go-forward model is **declarative reconciliation on open**, not a numbered
migration ladder. `anosqlc_migrate.reconcile(conn, SCHEMA)`:

1. runs the declared `CREATE ... IF NOT EXISTS` (creating anything missing, no-oping the
   rest), then
2. `ALTER TABLE ADD COLUMN` for any column the declared schema has that the live table
   lacks.

It is strictly additive and lossless — it never drops, renames, or narrows. Anything
non-additive (a removed column/table, a type change, a `NOT NULL` column without a
default) is refused with `ReconcileError`. That refusal is the boundary where a
**datamod** takes over: an ordered, run-once, guarded step of raw SQL recorded in the
`anosqlc_datamod` ledger table. A datamod is `(name, should_run, apply)` — `should_run`
guards over the *live* data so a fresh DB skips it, and `apply` is the author's
responsibility to make idempotent/resumable (the framework only guarantees
run-once-by-name). Datamods carry no codegen dependency; they see the table as it
actually is.

`Migrator(SCHEMA, datamods=pkg)` (and `AsyncMigrator`) packages both as an open-time
hook: reconcile, then run pending datamods.

The generated `migrate()` method and `_MIGRATIONS` tuple (a name + `sha256` ledger in
`anosqlc_migration`) are **legacy/transitional** — kept so nothing breaks, but new
consumers use the reconcile/`Migrator` path.

## Using it

### Bazel (the normal path)

The `//projects/anosqlc:defs.bzl` rules run the compiler in the build graph. The idiom
is one `.sql` per model under a `sql/` directory, globbed into a single driver whose
output lands beside your package so it imports as `<pkg>._queries`:

```starlark
load("//projects/anosqlc:defs.bzl", "anosqlc_codegen")

anosqlc_codegen(
    name = "queries_gen",
    srcs = glob(["src/rubberstamp/sql/*.sql"]),
    out = "src/rubberstamp/_queries.py",   # import path: rubberstamp._queries
)

py_library(
    name = "lib",
    srcs = glob(["src/**/*.py"]) + [":queries_gen"],
    imports = ["src"],
    deps = ["//projects/anosqlc/runtime:lib"],   # + //projects/anosqlc/migrate:lib if using Migrator
)
```

The generated file is written into `bazel-bin`, so the `glob(["src/**/*.py"])` on disk
never sees it — there is no source/genfile collision. `anosqlc_library` is a thin
convenience macro wrapping codegen + a `py_library` for standalone drivers.

### CLI

```sh
anosqlc --out driver.py queries.sql [more.sql ...]
anosqlc --backend namedtuple --frozen --out driver.py src/pkg/sql/
```

A directory argument expands to its `*.sql` files in sorted order. With no `--out` the
source goes to stdout.

### Wiring a consumer

The one-call factory:

```python
from anosqlc_migrate import Migrator
from mypkg._queries import SCHEMA, connect

q = connect("store.db", hooks=[Migrator(SCHEMA)])   # reconciles on open
rows = q.list_dispatches(pr_number=42).fetchall()
```

Or build the connection explicitly when you need a knob the factory doesn't expose
(see the gotchas below):

```python
from anosqlc_runtime import ConnectionBuilder
from anosqlc_migrate import Migrator
from mypkg._queries import SCHEMA, Queries

conn = ConnectionBuilder("store.db", check_same_thread=False).with_hooks(Migrator(SCHEMA)).open()
q = Queries(conn)
```

`ConnectionBuilder` applies house pragmas — `DEFAULT_PRAGMAS` is WAL + `foreign_keys=ON`
+ `synchronous=NORMAL`, and it opens with `isolation_level=None` (autocommit) so that
explicit `BEGIN`/`COMMIT` — including `transaction()` — behaves predictably. Hooks are
**lifecycle, not middleware**: they fire once at open, they don't interpose on the query
path (per-query interception would be a separate mechanism, deliberately not conflated).

### Config knobs

Exposed identically on the CLI, the `Options` dataclass, and the `anosqlc_codegen` rule:

| Knob | Default | Meaning |
|------|---------|---------|
| `backend` | `dataclass` | Record type: `dataclass` (mutable) or `namedtuple` (frozen-only). |
| `frozen` | `false` | Emit immutable records. Required for `namedtuple`. |
| `crud` (`--no-crud`) | on | Auto-generate CRUD per table. |
| `dialect` / `driver` | `sqlite3` | The only backend today; the seam is threaded for more. |
| `module_doc` | — | Docstring for the generated module. |
| `out` | stdout / `<name>.py` | Output path (use one under `src/` to control the import name). |

## Design decisions

- **Keep the `:name` param syntax**, not `{{ templating }}`. The specs stay valid-ish
  SQL that tools (and sqlfluff) can read.
- **Default record is a mutable `@dataclass`.** Records retain their primary key, so the
  common flow is *pull → mutate in place → upsert-by-id*. `frozen` is an opt-in flag;
  `namedtuple` is a frozen-only backend (constructing `Options(backend="namedtuple",
  frozen=False)` raises).
- **The `dialect="sqlite3"` seam is threaded everywhere** even though sqlite3 is the
  only implementation. Everything database-specific — standing up the ephemeral schema
  DB, introspection, the row-recovery "games", `IF NOT EXISTS` injection — lives behind
  the `Dialect` class, so a Postgres backend (or sqlite-only `rowid` capture) is a
  subclass, not a rewrite.
- **Codegen is template-driven** (jinja2 resources, not inline strings), so emitted
  layout is edited in one readable place.
- **Constant runtime code is shared, not regenerated.** The result/connection machinery
  lives in `anosqlc_runtime`; only the schema- and query-specific code is emitted.
- **Generated files are not linted.** They carry `# ruff: noqa`, live in `bazel-bin`,
  and are never hand-edited.

The in-tree consumers are `rubberstamp` and `deliverator` (sync), `doorman` (async),
and `margin`; their per-model specs are globbed and the auto-CRUD + filter + conflict
writes cover the large majority of a typical store's queries, leaving only aggregates,
computed merges, and guarded/predicate writes hand-written.

## Consumer gotchas

Sharp edges found wiring the first real consumers — the docs don't otherwise flag them:

1. **The generated `connect()` does not expose `check_same_thread`.** It only takes
   `(path, hooks, pragmas)`, and `ConnectionBuilder` defaults `check_same_thread=True`.
   Starlette's `TestClient` runs the app in a portal thread, so a connection opened in a
   fixture blows up with `sqlite3.ProgrammingError: SQLite objects created in a thread
   can only be used in that same thread`. Fix: build through `ConnectionBuilder(path,
   check_same_thread=False)` directly. Only safe if every DB touch is on the event loop
   (async handlers + lifespan); a background writer thread needs its own lock first.
2. **sqlfluff cannot parse `LIMIT :param`.** It reports "Found unparsable section" and
   then refuses to *fix* any violation in that whole file, so `//tools/lint:sqlfluff_lint`
   fails with a pile of unrelated layout errors. Don't parametrise `LIMIT` in the spec —
   drop it and use the runtime builder: `q.recent_rows().limit(500)`. Relatedly,
   sqlfluff's `AL09` rejects self-aliases (`o.id AS id`); only alias columns you are
   actually renaming.
3. **A new anosqlc package (or any workspace member with deps) needs a
   `uv.override_package` line in `MODULE.bazel`** (and `uv lock` run), not just a root
   `pyproject.toml` entry — otherwise the whole `@pypi` hub fails to resolve. The three
   anosqlc packages are registered there.

## SQL linting

anosql specs are linted/formatted by **sqlfluff** (repo root `.sqlfluff`): SQLite
dialect, `placeholder` templater with `param_style = colon` so `:binds` parse, keywords
upper / identifiers lower. A handful of rules are disabled on purpose — `AM04` (`SELECT
*` has unknown column count — intentional, that's the struct-reuse win), `RF02`/`RF03`
(single-table queries don't need column qualifiers), `ST06` (column order is meaningful:
it's the struct field order), `CP03` (leave `COUNT()` casing alone). It runs via
`//tools/lint:sqlfluff_lint` and is folded into `./tools/fmt.sh` / `./tools/lint.sh`.
Spec whitespace does not affect goldens — anosqlc normalises SQL before embedding it.

## Testing

All validation goes through Bazel:

```sh
bazel test //projects/anosqlc/...          # compiler + runtime + migrate
bazel build //projects/anosqlc/...         # validate the codegen build graph
```

The load-bearing tests (`compiler/test/test_compile.py`) compile a fixture, `exec` the
generated source, and drive both `Queries` (against `sqlite3`) and `AsyncQueries`
(against `aiosqlite`) end-to-end — proving the *generated* code is correct, not just
that the compiler runs. The `anosqlc_codegen` rule is self-validated in
`compiler/BUILD.bazel`: the fixture is compiled through the build graph and imported by
a test on every run. The byte-stable golden (`compiler/test/golden/reviews_dataclass.py`)
is regenerated via the CLI when the emitter changes.

## Layout

```
projects/anosqlc/
  defs.bzl                       # anosqlc_codegen rule + anosqlc_library macro (stable load path)
  compiler/  (anosqlc)
    src/anosqlc/
      model.py                   # IR (Op/Param/Column/RowType/Query/Table/Module) + naming/type helpers
      parse.py                   # -- name: dialect → RawQuery (port of anosql.core.load_methods)
      dialect.py                 # Dialect seam + Sqlite3Dialect (introspection, the "games", SCHEMA DDL)
      resolve.py                 # raw queries → typed Module (migrations-as-schema, struct reuse)
      crud.py                    # auto-CRUD per table
      codegen.py                 # IR → jinja2 render context (Options lives here)
      compile.py                 # parse → resolve → codegen pipeline
      __main__.py                # CLI
      templates/{module.py.j2, macros.j2}
  runtime/   (anosqlc_runtime)
    src/anosqlc_runtime/
      connection.py              # ConnectionBuilder / AsyncConnectionBuilder + Hook protocols + DEFAULT_PRAGMAS
      results.py                 # Result / AsyncResult lazy chainable builders
  migrate/   (anosqlc_migrate)
    src/anosqlc_migrate/
      reconcile.py               # additive reconcile + ReconcileError
      datamods.py                # ordered/run-once/guarded datamod ledger
      migrator.py                # Migrator / AsyncMigrator open-time hooks
      introspect.py              # dependency-free PRAGMA schema reflection
```
