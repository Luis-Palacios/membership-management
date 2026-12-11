"""row level security on every tenant table

Multi-tenancy spec, rules 26-28 and migration (4). Every table with `church_id` except the ones in
`data.rls.NO_RLS_TABLES` gets RLS enabled and the one `tenant_isolation` policy. It is ENABLEd, not
FORCEd: the owner role (this migration, the seed) bypasses it, so backfills and fixes can touch every
church, and the app role (which owns nothing and has no BYPASSRLS) is filtered.

No grants here: the app role's privileges come from the infra scripts' `ALTER DEFAULT PRIVILEGES FOR
ROLE <owner>` (SELECT, INSERT, UPDATE, DELETE on every table the owner creates), so nothing new is
needed, and the role's name isn't written in any migration. That includes `churches`, which the app
role may write (PUT /internal/churches/{id} goes through the API).

Revision ID: b8d4e6a2c917
Revises: f1a9c3e7b520
Create Date: 2026-12-11 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from membership_management.data.rls import NO_RLS_TABLES, POLICY_CONDITION, POLICY_NAME

revision: str = "b8d4e6a2c917"
down_revision: str | Sequence[str] | None = "f1a9c3e7b520"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _tenant_tables() -> list[str]:
    insp = sa.inspect(op.get_bind())
    return sorted(
        t
        for t in insp.get_table_names()
        if t not in NO_RLS_TABLES and "church_id" in {c["name"] for c in insp.get_columns(t)}
    )


def upgrade() -> None:
    for table in _tenant_tables():
        op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(
            f'CREATE POLICY {POLICY_NAME} ON "{table}" '
            f"USING ({POLICY_CONDITION}) WITH CHECK ({POLICY_CONDITION})"
        )


def downgrade() -> None:
    for table in _tenant_tables():
        op.execute(f'DROP POLICY {POLICY_NAME} ON "{table}"')
        op.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')
