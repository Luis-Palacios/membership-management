"""row level security on every tenant table

Multi-tenancy spec, rules 26-28 and migration (4). Every tenant table except `churches`,
`outbox_events` and `alembic_version` gets RLS enabled and the one `tenant_isolation` policy. It is
ENABLEd, not FORCEd: the owner role (this migration, the seed) bypasses it, so backfills and fixes can
touch every church, and the app role (which owns nothing and has no BYPASSRLS) is filtered.

No grants here: the app role's privileges come from the infra scripts' `ALTER DEFAULT PRIVILEGES FOR
ROLE <owner>` (SELECT, INSERT, UPDATE, DELETE on every table the owner creates), so nothing new is
needed, and the role's name isn't written in any migration. That includes `churches`, which the app
role may write (PUT /internal/churches/{id} goes through the API).

Frozen on purpose: the policy text and the 46 tables are written out here, not imported from
`data/rls.py` and not read from the database, so this revision does the same thing whenever it runs
and whatever the application code says later. A table added after this revision gets its own
migration.

Revision ID: b8d4e6a2c917
Revises: f1a9c3e7b520
Create Date: 2026-12-11 15:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "b8d4e6a2c917"
down_revision: str | Sequence[str] | None = "f1a9c3e7b520"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY_NAME = "tenant_isolation"
POLICY_CONDITION = "church_id = current_setting('app.church_id', true)"

# Without RLS, and why: `churches` (the worker reads every church; the tenant dependency reads one before
# any church is set; the app role writes it for PUT /internal/churches/{id}), `outbox_events`
# (worker-only, each event carries church_id), `alembic_version` (bookkeeping).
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
    for table in TENANT_TABLES:
        op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(
            f'CREATE POLICY {POLICY_NAME} ON "{table}" '
            f"USING ({POLICY_CONDITION}) WITH CHECK ({POLICY_CONDITION})"
        )


def downgrade() -> None:
    for table in TENANT_TABLES:
        op.execute(f'DROP POLICY {POLICY_NAME} ON "{table}"')
        op.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')
