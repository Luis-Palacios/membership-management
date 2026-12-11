"""backfill prayer requests from the last 8 church weeks of reports

Revision ID: a7d3c5e1f942
Revises: 027e187949b9
Create Date: 2026-12-09 16:30:00.000000

Prayer requests rule 11: each prayer item of a submitted, held report with a meeting date in the 8 church
weeks before the deploy becomes a `praying` request (rule 5). Older reports are left alone. Items that
already carry a request are skipped, so running it twice creates nothing new. Plain SQL on purpose: a
migration never imports the services, which change after it.
"""

import os
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "a7d3c5e1f942"
down_revision: str | Sequence[str] | None = "027e187949b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BACKFILL_WEEKS = 8

ELIGIBLE_ITEMS = sa.text(
    """
    SELECT i.id AS item_id, i.text, r.id AS report_id, r.small_group_id, r.meeting_date,
           COALESCE(r.submitted_at, now()) AS submitted_at,
           m.id AS member_id, COALESCE(m.user_id, '') AS user_id
    FROM small_group_report_items i
    JOIN small_group_reports r ON r.id = i.report_id
    JOIN members m ON m.id = COALESCE(r.submitted_by_member_id, r.started_by_member_id)
    WHERE i.section = 'prayer'
      AND i.prayer_request_id IS NULL
      AND r.status = 'submitted'
      AND r.held
      AND r.meeting_date >= :since
      AND r.meeting_date <= :today
    ORDER BY r.meeting_date, r.id, i.position, i.id
    """
)

INSERT_REQUEST = sa.text(
    """
    INSERT INTO prayer_requests (
        small_group_id, requested_on, text, visibility, status, unlinked_from_report,
        source_report_id, author_user_id, author_member_id, last_activity_at, created_at, updated_at
    )
    VALUES (
        :small_group_id, :meeting_date, :text, 'group', 'praying', false,
        :report_id, :user_id, :member_id, :submitted_at, :submitted_at, :submitted_at
    )
    RETURNING id
    """
)

COPY_PEOPLE = sa.text(
    """
    INSERT INTO prayer_request_people (prayer_request_id, member_id, guest_id)
    SELECT :request_id, p.member_id, p.guest_id
    FROM small_group_report_item_people p
    WHERE p.item_id = :item_id
    """
)

INSERT_CREATED = sa.text(
    """
    INSERT INTO prayer_request_updates (prayer_request_id, kind, data, author_member_id, created_at)
    VALUES (:request_id, 'created', CAST(:data AS jsonb), :member_id, :submitted_at)
    """
)

LINK_ITEM = sa.text("UPDATE small_group_report_items SET prayer_request_id = :request_id WHERE id = :item_id")

# The same statements once `church_id` exists (it is added by a later revision, so `upgrade` never sees it;
# the tests run `backfill` on the current schema): each row carries its report's church.
ELIGIBLE_ITEMS_CHURCH = sa.text(
    str(ELIGIBLE_ITEMS).replace("SELECT i.id AS item_id,", "SELECT r.church_id, i.id AS item_id,")
)
INSERT_REQUEST_CHURCH = sa.text(
    """
    INSERT INTO prayer_requests (
        church_id, small_group_id, requested_on, text, visibility, status, unlinked_from_report,
        source_report_id, author_user_id, author_member_id, last_activity_at, created_at, updated_at
    )
    VALUES (
        :church_id, :small_group_id, :meeting_date, :text, 'group', 'praying', false,
        :report_id, :user_id, :member_id, :submitted_at, :submitted_at, :submitted_at
    )
    RETURNING id
    """
)
COPY_PEOPLE_CHURCH = sa.text(
    """
    INSERT INTO prayer_request_people (church_id, prayer_request_id, member_id, guest_id)
    SELECT :church_id, :request_id, p.member_id, p.guest_id
    FROM small_group_report_item_people p
    WHERE p.item_id = :item_id
    """
)
INSERT_CREATED_CHURCH = sa.text(
    """
    INSERT INTO prayer_request_updates
        (church_id, prayer_request_id, kind, data, author_member_id, created_at)
    VALUES (:church_id, :request_id, 'created', CAST(:data AS jsonb), :member_id, :submitted_at)
    """
)


def _church_window() -> tuple[date, date]:
    """Today by the church's clock and the Sunday that opens the window (8 church weeks, Sunday to Saturday,
    before the current one). Same CHURCH_TIMEZONE as the API; not read from its settings, which a migration
    shouldn't import."""
    zone = ZoneInfo(os.environ.get("CHURCH_TIMEZONE", "America/Managua"))
    today = datetime.now(zone).date()
    this_sunday = today - timedelta(days=today.isoweekday() % 7)
    return this_sunday - timedelta(weeks=BACKFILL_WEEKS), today


def upgrade() -> None:
    """Create a request for each prayer item of the last 8 church weeks that has none."""
    if context.is_offline_mode():
        # `--sql` only previews the schema: the data work needs the rows it reads.
        return
    since, today = _church_window()
    backfill(op.get_bind(), since, today)


def backfill(connection: sa.Connection, since: date, today: date) -> int:
    """The work of `upgrade`, for the window `since` to `today` (church dates). Returns how many requests
    it created; the tests call it with their own window."""
    created = 0
    tenant = "church_id" in {c["name"] for c in sa.inspect(connection).get_columns("prayer_requests")}
    eligible = ELIGIBLE_ITEMS_CHURCH if tenant else ELIGIBLE_ITEMS
    insert_request = INSERT_REQUEST_CHURCH if tenant else INSERT_REQUEST
    copy_people = COPY_PEOPLE_CHURCH if tenant else COPY_PEOPLE
    insert_created = INSERT_CREATED_CHURCH if tenant else INSERT_CREATED
    for item in connection.execute(eligible, {"since": since, "today": today}).mappings().all():
        church = {"church_id": item["church_id"]} if tenant else {}
        request_id = connection.execute(
            insert_request,
            {
                **church,
                "small_group_id": item["small_group_id"],
                "meeting_date": item["meeting_date"],
                "text": item["text"],
                "report_id": item["report_id"],
                "user_id": item["user_id"],
                "member_id": item["member_id"],
                "submitted_at": item["submitted_at"],
            },
        ).scalar_one()
        connection.execute(copy_people, {**church, "request_id": request_id, "item_id": item["item_id"]})
        data = f'{{"reportId": {item["report_id"]}, "meetingDate": "{item["meeting_date"].isoformat()}"}}'
        connection.execute(
            insert_created,
            {
                **church,
                "request_id": request_id,
                "data": data,
                "member_id": item["member_id"],
                "submitted_at": item["submitted_at"],
            },
        )
        connection.execute(LINK_ITEM, {"request_id": request_id, "item_id": item["item_id"]})
        created += 1
    return created


def downgrade() -> None:
    """Nothing to undo here: the previous revision's downgrade drops the tables and the items' link, and
    leaving the requests in place means a downgrade followed by an upgrade creates nothing twice."""
