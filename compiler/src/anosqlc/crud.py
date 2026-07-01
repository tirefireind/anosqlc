"""Auto-generate the standard CRUD queries for every table from the schema.

Most store queries are predictable: insert a row, get/update/delete it by primary
key, list the table, upsert. Since anosqlc already has the full schema (columns +
primary key) from the migrations, it derives those for every table so users only
write the *interesting* queries. A hand-written query whose name collides with a
generated one wins — that's how you override the default: just write the query.

Generated names (``<t>`` = the snake_cased table name):
  ``insert_<t>``  — INSERT all columns, returns the new rowid
  ``get_<t>``     — SELECT * WHERE pk, returns the table struct or None
  ``list_<t>``    — SELECT * (a streaming result builder)
  ``update_<t>``  — UPDATE non-key columns WHERE pk
  ``delete_<t>``  — DELETE WHERE pk
  ``upsert_<t>``  — INSERT ... ON CONFLICT(pk) DO UPDATE

``insert``/``get``/``update``/``delete``/``upsert`` are only emitted for tables
with a primary key (so views and pk-less tables get just ``list``).
"""

from __future__ import annotations

from anosqlc.model import Op, Param, Query, RowType, Table, snake


def _params(names: list[str], table: Table) -> tuple[Param, ...]:
    types = {c.name: c.type for c in table.columns}
    return tuple(Param(name=n, type=types.get(n, "Any")) for n in names)


def _table_row(table: Table) -> RowType:
    return RowType(name=table.name, columns=table.columns, reused_table=table.name)


def _insert_columns(table: Table) -> list[str]:
    """Columns a caller supplies on insert (the auto-assigned pk is omitted).

    Only an ``AUTOINCREMENT`` key is omitted — a *natural* ``INTEGER PRIMARY KEY``
    (a PR number, comment id) is supplied like any other column."""
    if table.autoincrement:
        return [c.name for c in table.columns if c.name != table.autoincrement]
    return [c.name for c in table.columns]


def _q(out: list[Query], taken: set[str], query: Query) -> None:
    if query.name in taken:
        return  # a hand-written (or earlier) query owns this name; don't shadow it
    taken.add(query.name)
    out.append(query)


def crud_queries(tables: tuple[Table, ...], taken: set[str]) -> list[Query]:
    """Standard CRUD queries for each table, skipping names already in ``taken``.

    ``taken`` is mutated to include the names generated here.
    """
    out: list[Query] = []
    for t in tables:
        base = snake(t.table)
        cols = [c.name for c in t.columns]
        non_pk = [c.name for c in t.columns if c.name not in t.pk]

        _q(
            out,
            taken,
            Query(
                name=f"list_{base}",
                op=Op.SELECT,
                sql=f"SELECT * FROM {t.table}",
                doc=f"All rows of `{t.table}`.",
                params=(),
                row=_table_row(t),
            ),
        )

        if not t.pk:
            continue  # views / pk-less tables: list only

        ins = _insert_columns(t)
        _q(
            out,
            taken,
            Query(
                name=f"insert_{base}",
                op=Op.INSERT_RETURNING,  # no RETURNING clause -> lastrowid
                sql=f"INSERT INTO {t.table} ({', '.join(ins)}) VALUES ({', '.join(':' + c for c in ins)})",
                doc=f"Insert a row into `{t.table}`; returns the new rowid.",
                params=_params(ins, t),
                row=None,
            ),
        )

        where = " AND ".join(f"{c} = :{c}" for c in t.pk)
        _q(
            out,
            taken,
            Query(
                name=f"get_{base}",
                op=Op.SELECT_ONE,
                sql=f"SELECT * FROM {t.table} WHERE {where}",
                doc=f"Fetch the `{t.table}` row by primary key.",
                params=_params(list(t.pk), t),
                row=_table_row(t),
            ),
        )
        _q(
            out,
            taken,
            Query(
                name=f"delete_{base}",
                op=Op.MODIFY,
                sql=f"DELETE FROM {t.table} WHERE {where}",
                doc=f"Delete the `{t.table}` row by primary key.",
                params=_params(list(t.pk), t),
                row=None,
            ),
        )

        if non_pk:
            set_clause = ", ".join(f"{c} = :{c}" for c in non_pk)
            _q(
                out,
                taken,
                Query(
                    name=f"update_{base}",
                    op=Op.MODIFY,
                    sql=f"UPDATE {t.table} SET {set_clause} WHERE {where}",
                    doc=f"Update the non-key columns of a `{t.table}` row by primary key.",
                    params=_params(non_pk + list(t.pk), t),
                    row=None,
                ),
            )
            on_update = ", ".join(f"{c} = excluded.{c}" for c in non_pk)
            _q(
                out,
                taken,
                Query(
                    name=f"upsert_{base}",
                    op=Op.MODIFY,
                    sql=(
                        f"INSERT INTO {t.table} ({', '.join(cols)}) "
                        f"VALUES ({', '.join(':' + c for c in cols)}) "
                        f"ON CONFLICT ({', '.join(t.pk)}) DO UPDATE SET {on_update}"
                    ),
                    doc=f"Insert or update a `{t.table}` row (upsert on primary key).",
                    params=_params(cols, t),
                    row=None,
                ),
            )

        # --- conflict-handling writes (mechanical actions: ignore/replace/merge) ---
        # First-write-wins: insert, skip on any unique/PK conflict. The rowcount
        # (0 ignored, 1 inserted) tells the caller whether it took.
        _q(
            out,
            taken,
            Query(
                name=f"insert_or_ignore_{base}",
                op=Op.MODIFY,
                sql=f"INSERT OR IGNORE INTO {t.table} ({', '.join(ins)}) VALUES ({', '.join(':' + c for c in ins)})",
                doc=f"Insert into `{t.table}`, ignoring the row on conflict; returns rowcount (0 = ignored).",
                params=_params(ins, t),
                row=None,
            ),
        )
        # Last-write-wins, whole row. Skipped for an AUTOINCREMENT pk: OR REPLACE
        # is delete-then-insert, which would re-assign that id (and fire triggers).
        if not t.autoincrement:
            _q(
                out,
                taken,
                Query(
                    name=f"replace_{base}",
                    op=Op.MODIFY,
                    sql=f"INSERT OR REPLACE INTO {t.table} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})",
                    doc=f"Insert or replace a whole `{t.table}` row (delete-then-insert on conflict; fires triggers).",
                    params=_params(cols, t),
                    row=None,
                ),
            )
        # Upsert keyed on each non-PK unique index (keeps the rowid; merges the rest).
        for _idx_name, idx_cols in t.unique_indexes:
            if tuple(idx_cols) == t.pk:
                continue  # same as the primary-key upsert above
            set_cols = [c for c in ins if c not in idx_cols]
            if not set_cols:
                continue  # nothing to merge -> insert_or_ignore already covers it
            by = "_".join(snake(c) for c in idx_cols)
            on_uniq = ", ".join(f"{c} = excluded.{c}" for c in set_cols)
            _q(
                out,
                taken,
                Query(
                    name=f"upsert_{base}_by_{by}",
                    op=Op.MODIFY,
                    sql=(
                        f"INSERT INTO {t.table} ({', '.join(ins)}) "
                        f"VALUES ({', '.join(':' + c for c in ins)}) "
                        f"ON CONFLICT ({', '.join(idx_cols)}) DO UPDATE SET {on_uniq}"
                    ),
                    doc=f"Insert or update a `{t.table}` row, keyed on the unique ({', '.join(idx_cols)}).",
                    params=_params(ins, t),
                    row=None,
                ),
            )
    return out
