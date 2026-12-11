"""add churches

The church is the tenant (multi-tenancy spec, rules 1 and 20). The settings that were environment
variables (CHURCH_TIMEZONE, GUEST_GROUPS_ENABLED, REPORT_REMINDER_DAY, REPORT_REMINDER_TIME) become
columns, and Petra Managua's row is seeded with its production values (hard-coded, no environment).

Revision ID: c4e8a1d7f203
Revises: a7d3c5e1f942
Create Date: 2026-12-10 09:00:00.000000

"""

from collections.abc import Sequence
from datetime import time

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e8a1d7f203"
down_revision: str | Sequence[str] | None = "a7d3c5e1f942"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Auth-server's organization id for the first church (spec, rule 3).
PETRA_MANAGUA = "petra-managua"


def upgrade() -> None:
    """Upgrade schema."""
    churches = op.create_table(
        "churches",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("guest_groups_enabled", sa.Boolean(), nullable=False),
        sa.Column("report_reminder_day", sa.SmallInteger(), nullable=False),
        sa.Column("report_reminder_time", sa.Time(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "report_reminder_day BETWEEN 1 AND 7", name=op.f("ck_churches_report_reminder_day_valid")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_churches")),
    )
    # Deterministic: Petra Managua's production values, whatever the migrate task's environment holds.
    # `PUT /internal/churches/petra-managua` changes them later.
    op.bulk_insert(
        churches,
        [
            {
                "id": PETRA_MANAGUA,
                "timezone": "America/Managua",
                "guest_groups_enabled": True,
                "report_reminder_day": 6,  # ISO weekday, Saturday
                "report_reminder_time": time(8, 0),
            }
        ],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("churches")
