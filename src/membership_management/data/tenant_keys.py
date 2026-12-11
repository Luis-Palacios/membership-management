"""The composite keys of a tenant table (multi-tenancy spec, rules 24 and 25), applied to every model as
its class is created (`MemberManagementBase.__init_subclass__`), so no table can forget them:

- `UNIQUE (church_id, id)` on every table with an `id`, the target of the foreign keys below; a table
  without an `id` (a link table keyed by other columns) gets an index on `church_id` instead, unless
  `church_id` is already part of its primary key;
- every foreign key `x_id -> t.id` becomes `(x_id, church_id) -> (t.id, t.church_id)`: a row can't point
  at another church's row, even through a bug. `ON DELETE SET NULL` becomes `SET NULL (x_id)` so the
  church isn't nulled with it (PostgreSQL 15+);
- every other unique constraint and unique index gets `church_id` first: it is unique within a church,
  and the same email, user or legacy id can exist in two.

Constraint and index names are kept, so the migration only drops and re-creates them under the same
names. `alembic check` (models against the database) is the proof that the migration says the same.
"""

from sqlalchemy import ForeignKeyConstraint, Index, Table, UniqueConstraint

TENANT_COLUMN = "church_id"


def make_tenant_keys(table: Table) -> None:
    if TENANT_COLUMN not in table.c:
        return
    _rewrite_foreign_keys(table)
    _rewrite_unique_constraints(table)
    _rewrite_unique_indexes(table)
    if "id" in table.c:
        table.append_constraint(UniqueConstraint(TENANT_COLUMN, "id", name=f"uq_{table.name}_church_id_id"))
    elif TENANT_COLUMN not in table.primary_key.columns:
        Index(f"ix_{table.name}_church_id", table.c[TENANT_COLUMN])


def _rewrite_foreign_keys(table: Table) -> None:
    for old in [c for c in table.constraints if isinstance(c, ForeignKeyConstraint)]:
        if TENANT_COLUMN in old.column_keys:
            continue
        specs = [element._get_colspec() for element in old.elements]
        referred_table = specs[0].rsplit(".", 1)[0]
        columns = list(old.column_keys)
        ondelete = old.ondelete
        if ondelete is not None and ondelete.upper() == "SET NULL":
            ondelete = f"SET NULL ({', '.join(columns)})"
        for element in old.elements:
            element.parent.foreign_keys.discard(element)
            table.foreign_keys.discard(element)
        table.constraints.discard(old)
        table.append_constraint(
            ForeignKeyConstraint(
                [*columns, TENANT_COLUMN],
                [*specs, f"{referred_table}.{TENANT_COLUMN}"],
                name=old.name,
                ondelete=ondelete,
                onupdate=old.onupdate,
                deferrable=old.deferrable,
                initially=old.initially,
            )
        )


def _rewrite_unique_constraints(table: Table) -> None:
    for old in [c for c in table.constraints if isinstance(c, UniqueConstraint)]:
        columns = [c.name for c in old.columns]
        if TENANT_COLUMN in columns:
            continue
        table.constraints.discard(old)
        table.append_constraint(UniqueConstraint(TENANT_COLUMN, *columns, name=old.name))


def _rewrite_unique_indexes(table: Table) -> None:
    for old in [i for i in table.indexes if i.unique]:
        if TENANT_COLUMN in {c.name for c in old.columns}:
            continue
        table.indexes.discard(old)
        postgresql = old.dialect_options["postgresql"]
        Index(
            old.name,
            table.c[TENANT_COLUMN],
            *old.expressions,
            unique=True,
            postgresql_where=postgresql["where"],
        )
