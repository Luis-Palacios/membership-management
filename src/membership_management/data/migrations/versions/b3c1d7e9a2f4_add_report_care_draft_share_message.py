"""add report care draft share message

Revision ID: b3c1d7e9a2f4
Revises: 90d25462f27d
Create Date: 2026-12-05 19:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3c1d7e9a2f4"
down_revision: str | Sequence[str] | None = "90d25462f27d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("report_care_drafts", sa.Column("share_message", sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("report_care_drafts", "share_message")
