"""per-church unique keys and composite foreign keys

Multi-tenancy spec, rules 24 and 25. On every tenant table (every table with `church_id`):

- `UNIQUE (church_id, id)` on each table with an `id`, the target of the foreign keys;
- every foreign key `(x_id) -> (id)` becomes `(x_id, church_id) -> (id, church_id)`, same name; an
  `ON DELETE SET NULL` becomes `SET NULL (x_id)` so the church isn't nulled with it;
- every other unique constraint and unique index (partial and expression ones too) gets `church_id`
  first, same name;
- `notification_preferences` and `report_reminder_runs` get `church_id` in their primary key; a table
  with neither an `id` nor `church_id` in its key gets `ix_<table>_church_id`.

It works by reflection, so it needs no list of tables or constraints, and the downgrade is the same
walk backwards. Every statement runs in the migration's transaction.

Revision ID: f1a9c3e7b520
Revises: d2b7f09a5e41
Create Date: 2026-12-11 12:00:00.000000

"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "f1a9c3e7b520"
down_revision: str | Sequence[str] | None = "d2b7f09a5e41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHURCH = "church_id"
# Tables whose primary key gains `church_id` (they have no `id`).
KEYED_BY_CHURCH = {
    "notification_preferences": ["user_id", "category", "channel"],
    "report_reminder_runs": ["week_start"],
}


def _tenant_tables(insp: sa.Inspector) -> list[str]:
    return sorted(
        t
        for t in insp.get_table_names()
        if t != "churches" and CHURCH in {c["name"] for c in insp.get_columns(t)}
    )


def _quote(name: str) -> str:
    return op.get_bind().dialect.identifier_preparer.quote(name)


def _index_items(index: dict) -> list[str]:
    items = index.get("expressions") or index["column_names"]
    return [i if i.isidentifier() else f"({i})" for i in items]


def _create_unique_index(name: str, table: str, items: list[str], where: str | None) -> None:
    sql = f"CREATE UNIQUE INDEX {_quote(name)} ON {_quote(table)} ({', '.join(items)})"
    if where:
        sql += f" WHERE {where}"
    op.execute(sa.text(sql))


def _fk_ondelete(options: dict, columns: list[str]) -> str | None:
    ondelete = options.get("ondelete")
    if ondelete and ondelete.upper().startswith("SET NULL"):
        return f"SET NULL ({', '.join(columns)})"
    return ondelete


def _plain_ondelete(options: dict) -> str | None:
    ondelete = options.get("ondelete")
    if ondelete and ondelete.upper().startswith("SET NULL"):
        return "SET NULL"
    return ondelete


def _unique_indexes(insp: sa.Inspector, table: str) -> list[Any]:
    return [i for i in insp.get_indexes(table) if i["unique"] and "duplicates_constraint" not in i]


def _reflect(insp: sa.Inspector, tables: list[str]) -> tuple[dict[str, list[Any]], ...]:
    """Foreign keys, unique constraints and unique indexes per table, as plain dicts (the names are
    always set on this database; the reflection types call them optional)."""
    return (
        {t: list(insp.get_foreign_keys(t)) for t in tables},
        {t: list(insp.get_unique_constraints(t)) for t in tables},
        {t: _unique_indexes(insp, t) for t in tables},
    )


def _pk_names(insp: sa.Inspector) -> dict[str, Any]:
    return {t: insp.get_pk_constraint(t)["name"] for t in KEYED_BY_CHURCH}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = _tenant_tables(insp)
    foreign_keys, unique_constraints, unique_indexes = _reflect(insp, tables)
    has_id = {t for t in tables if "id" in {c["name"] for c in insp.get_columns(t)}}
    pk_names = _pk_names(insp)

    for table in tables:
        for fk in foreign_keys[table]:
            op.drop_constraint(fk["name"], table, type_="foreignkey")

    for table in tables:
        for uc in unique_constraints[table]:
            op.drop_constraint(uc["name"], table, type_="unique")
            op.create_unique_constraint(uc["name"], table, [CHURCH, *uc["column_names"]])
        for index in unique_indexes[table]:
            where = index["dialect_options"].get("postgresql_where")
            op.drop_index(index["name"], table_name=table)
            _create_unique_index(index["name"], table, [CHURCH, *_index_items(index)], where)
        if table in has_id:
            op.create_unique_constraint(f"uq_{table}_church_id_id", table, [CHURCH, "id"])

    for table, others in KEYED_BY_CHURCH.items():
        op.drop_constraint(pk_names[table], table, type_="primary")
        op.create_primary_key(pk_names[table], table, [CHURCH, *others])
    for table in tables:
        if table not in has_id and table not in KEYED_BY_CHURCH:
            op.create_index(f"ix_{table}_church_id", table, [CHURCH])

    for table in tables:
        for fk in foreign_keys[table]:
            columns = fk["constrained_columns"]
            op.create_foreign_key(
                fk["name"],
                table,
                fk["referred_table"],
                [*columns, CHURCH],
                [*fk["referred_columns"], CHURCH],
                ondelete=_fk_ondelete(fk["options"], columns),
                onupdate=fk["options"].get("onupdate"),
            )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = _tenant_tables(insp)
    foreign_keys, unique_constraints, unique_indexes = _reflect(insp, tables)
    pk_names = _pk_names(insp)

    for table in tables:
        for fk in foreign_keys[table]:
            op.drop_constraint(fk["name"], table, type_="foreignkey")

    for table in tables:
        for uc in unique_constraints[table]:
            op.drop_constraint(uc["name"], table, type_="unique")
            if uc["name"] == f"uq_{table}_church_id_id":
                continue
            op.create_unique_constraint(uc["name"], table, uc["column_names"][1:])
        for index in unique_indexes[table]:
            where = index["dialect_options"].get("postgresql_where")
            op.drop_index(index["name"], table_name=table)
            _create_unique_index(index["name"], table, _index_items(index)[1:], where)

    for table, others in KEYED_BY_CHURCH.items():
        op.drop_constraint(pk_names[table], table, type_="primary")
        op.create_primary_key(pk_names[table], table, others)
    for table in tables:
        if table not in KEYED_BY_CHURCH and any(
            i["name"] == f"ix_{table}_church_id" for i in insp.get_indexes(table)
        ):
            op.drop_index(f"ix_{table}_church_id", table_name=table)

    for table in tables:
        for fk in foreign_keys[table]:
            columns = fk["constrained_columns"][:-1]
            referred = fk["referred_columns"][:-1]
            op.create_foreign_key(
                fk["name"],
                table,
                fk["referred_table"],
                columns,
                referred,
                ondelete=_plain_ondelete(fk["options"]),
                onupdate=fk["options"].get("onupdate"),
            )
