"""add church_id to every tenant table

Every row belongs to one church (multi-tenancy spec, rules 1 and 23): `church_id` on every table
except `churches` and `alembic_version`, child tables and `outbox_events` included. Everything that
exists today is Petra Managua's. The column is added with a default so the backfill is one
catalogue change instead of a rewrite, and the default is dropped right away: `church_id` is NOT
NULL with no default, so a new row has to say whose it is (the API and the worker fill it in from
the tenant context).

The composite keys and per-church unique constraints come in the next revision.

Revision ID: d2b7f09a5e41
Revises: c4e8a1d7f203
Create Date: 2026-12-10 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d2b7f09a5e41"
down_revision: str | Sequence[str] | None = "c4e8a1d7f203"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PETRA_MANAGUA = "petra-managua"

# Frozen at this revision (a migration never reads the models): every table but `churches` and
# `alembic_version`.
TENANT_TABLES = (
    "care_case_events",
    "care_case_links",
    "care_case_owners",
    "care_case_people",
    "care_case_reads",
    "care_case_revisions",
    "care_cases",
    "care_log_conversation_comment_revisions",
    "care_log_conversation_comments",
    "care_log_conversation_notify_state",
    "care_log_conversation_reads",
    "care_log_conversations",
    "care_log_entries",
    "care_log_entry_note_revisions",
    "care_log_entry_notes",
    "care_log_entry_participants",
    "care_log_entry_people",
    "care_log_entry_revisions",
    "care_log_entry_share_recipients",
    "care_log_entry_shares",
    "guest_status_changes",
    "guests",
    "member_status_changes",
    "members",
    "notification_deliveries",
    "notification_preferences",
    "outbox_events",
    "prayer_request_people",
    "prayer_request_updates",
    "prayer_requests",
    "report_care_drafts",
    "report_conversation_comment_revisions",
    "report_conversation_comments",
    "report_conversation_notify_state",
    "report_conversation_reads",
    "report_conversations",
    "report_reminder_runs",
    "small_group_members",
    "small_group_no_meeting_weeks",
    "small_group_report_attendances",
    "small_group_report_item_people",
    "small_group_report_items",
    "small_group_reports",
    "small_group_roster_positions",
    "small_group_watch_opt_outs",
    "small_groups",
    "user_notifications",
)


def upgrade() -> None:
    """Upgrade schema."""
    for table in TENANT_TABLES:
        op.add_column(
            table,
            sa.Column("church_id", sa.String(), nullable=False, server_default=PETRA_MANAGUA),
        )
        op.alter_column(table, "church_id", server_default=None)


def downgrade() -> None:
    """Downgrade schema."""
    for table in reversed(TENANT_TABLES):
        op.drop_column(table, "church_id")
