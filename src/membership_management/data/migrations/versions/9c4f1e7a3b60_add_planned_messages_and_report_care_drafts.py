"""add planned messages and report care drafts

Revision ID: 9c4f1e7a3b60
Revises: 5b8e2d7a1c94
Create Date: 2026-12-02 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "9c4f1e7a3b60"
down_revision: str | Sequence[str] | None = "5b8e2d7a1c94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLAN_KINDS = "ck_care_log_entries_plan_kinds"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint(op.f(_PLAN_KINDS), "care_log_entries", type_="check")
    op.create_check_constraint(
        op.f(_PLAN_KINDS),
        "care_log_entries",
        "kind IN ('call', 'message', 'meeting', 'visit') OR status = 'done'",
    )
    op.create_table(
        "report_care_drafts",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), nullable=False),
        sa.Column("report_id", sa.Integer(), nullable=False),
        sa.Column("author_user_id", sa.String(), nullable=False),
        sa.Column("author_member_id", sa.Integer(), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=True),
        sa.Column("guest_id", sa.Integer(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("author_perms", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "num_nonnulls(member_id, guest_id) = 1", name=op.f("ck_report_care_drafts_one_person")
        ),
        sa.ForeignKeyConstraint(
            ["author_member_id"], ["members.id"], name=op.f("fk_report_care_drafts_author_member_id_members")
        ),
        sa.ForeignKeyConstraint(
            ["guest_id"], ["guests.id"], name=op.f("fk_report_care_drafts_guest_id_guests")
        ),
        sa.ForeignKeyConstraint(
            ["member_id"], ["members.id"], name=op.f("fk_report_care_drafts_member_id_members")
        ),
        sa.ForeignKeyConstraint(
            ["report_id"],
            ["small_group_reports.id"],
            name=op.f("fk_report_care_drafts_report_id_small_group_reports"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_report_care_drafts")),
    )
    op.create_index(
        op.f("ix_report_care_drafts_author_member_id"),
        "report_care_drafts",
        ["author_member_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_report_care_drafts_report_id"), "report_care_drafts", ["report_id"], unique=False
    )
    op.create_index(
        "ix_report_care_drafts_report_id_author_user_id",
        "report_care_drafts",
        ["report_id", "author_user_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema. Fails (the CHECK refuses) while a planned or cancelled message exists: those are
    never deleted here."""
    op.drop_table("report_care_drafts")
    op.drop_constraint(op.f(_PLAN_KINDS), "care_log_entries", type_="check")
    op.create_check_constraint(
        op.f(_PLAN_KINDS), "care_log_entries", "kind IN ('call', 'meeting', 'visit') OR status = 'done'"
    )
