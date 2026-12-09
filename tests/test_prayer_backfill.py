"""Prayer requests, stage 6: the backfill of the last 8 church weeks (rule 11)."""

from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from care_db_support import CareDbTestCase
from prayer_support import PrayerRoutesTestCase
from sqlalchemy import select

from membership_management.data.prayer.models import (
    PrayerRequest,
    PrayerRequestUpdate,
    PrayerStatus,
    PrayerUpdateKind,
    PrayerVisibility,
)
from membership_management.data.small_groups.models import (
    ReportSection,
    SmallGroupReport,
    SmallGroupReportItem,
    SmallGroupReportItemPerson,
)

MIGRATIONS = Path(__file__).parent.parent / "src/membership_management/data/migrations/versions"
MIGRATION = MIGRATIONS / "a7d3c5e1f942_backfill_prayer_requests_from_reports.py"


def load_migration() -> Any:  # noqa: ANN401
    spec = importlib.util.spec_from_file_location("prayer_backfill_migration", MIGRATION)
    if spec is None or spec.loader is None:
        raise ImportError(str(MIGRATION))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# A deploy on Wednesday 2026-12-09: the window opens on the Sunday 8 weeks before that week's Sunday.
SINCE = date(2026, 10, 11)
TODAY = date(2026, 12, 9)


class WindowTest(CareDbTestCase):
    def test_the_window_opens_on_a_sunday_eight_weeks_before_this_church_week(self) -> None:
        since, today = load_migration()._church_window()
        self.assertEqual(6, since.weekday())  # a Sunday
        self.assertGreaterEqual((today - since).days, 56)
        self.assertLess((today - since).days, 56 + 7)


class BackfillTest(PrayerRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.migration = load_migration()

    def meeting(self, meeting_date: date, *, draft: bool = False, held: bool = True) -> SmallGroupReport:
        meeting = self.report(self.g1, meeting_date, by=self.lena, draft=draft, held=held)
        meeting.submitted_at = (
            None if draft else datetime(meeting_date.year, meeting_date.month, 1, tzinfo=UTC)
        )
        self.db.flush()
        return meeting

    def item(
        self,
        meeting: SmallGroupReport,
        text: str,
        section: ReportSection = ReportSection.PRAYER,
        *,
        position: int = 0,
        tagged: bool = False,
    ) -> SmallGroupReportItem:
        item = SmallGroupReportItem(
            report_id=meeting.id,
            section=section,
            position=position,
            text=text,
            people=[SmallGroupReportItemPerson(member_id=self.pia.id)] if tagged else [],
        )
        self.db.add(item)
        self.db.flush()
        return item

    def run_backfill(self) -> int:
        created: int = self.migration.backfill(self.db.connection(), SINCE, TODAY)
        self.db.expire_all()
        return created

    def requests(self) -> list[PrayerRequest]:
        return list(self.db.scalars(select(PrayerRequest).order_by(PrayerRequest.id)))

    def test_each_prayer_item_in_the_window_becomes_a_praying_request(self) -> None:
        meeting = self.meeting(date(2026, 11, 26))
        first = self.item(meeting, "Healing", position=0)
        second = self.item(meeting, f"For @{{member:{self.pia.id}}}", position=1, tagged=True)
        self.assertEqual(2, self.run_backfill())
        requests = self.requests()
        self.assertEqual(["Healing", f"For @{{member:{self.pia.id}}}"], [r.text for r in requests])
        request = requests[0]
        self.assertEqual(self.g1.id, request.small_group_id)
        self.assertEqual(date(2026, 11, 26), request.requested_on)
        self.assertEqual(PrayerVisibility.GROUP, request.visibility)
        self.assertEqual(PrayerStatus.PRAYING, request.status)
        self.assertEqual(meeting.id, request.source_report_id)
        self.assertFalse(request.unlinked_from_report)
        self.assertEqual((self.lena.id, "user-lena"), (request.author_member_id, request.author_user_id))
        self.assertEqual(meeting.submitted_at, request.created_at)
        self.assertEqual(meeting.submitted_at, request.last_activity_at)
        self.assertEqual([self.pia.id], [p.member_id for p in requests[1].people])
        self.assertEqual([], requests[0].people)
        events = list(
            self.db.scalars(
                select(PrayerRequestUpdate).where(PrayerRequestUpdate.prayer_request_id == request.id)
            )
        )
        self.assertEqual([PrayerUpdateKind.CREATED], [e.kind for e in events])
        self.assertEqual({"reportId": meeting.id, "meetingDate": "2026-11-26"}, events[0].data)
        self.assertEqual(meeting.submitted_at, events[0].created_at)
        self.db.refresh(first)
        self.db.refresh(second)
        self.assertEqual(
            [requests[0].id, requests[1].id], [first.prayer_request_id, second.prayer_request_id]
        )

    def test_running_it_twice_creates_nothing_new(self) -> None:
        self.item(self.meeting(date(2026, 11, 26)), "Healing")
        self.assertEqual(1, self.run_backfill())
        self.assertEqual(0, self.run_backfill())
        self.assertEqual(1, len(self.requests()))

    def test_older_reports_drafts_and_the_other_sections_are_left_alone(self) -> None:
        self.item(self.meeting(date(2026, 10, 4)), "Too old")
        self.item(self.meeting(date(2026, 11, 5), draft=True), "A draft")
        self.item(self.meeting(date(2026, 11, 12)), "Thanks", ReportSection.PRAISE)
        self.item(self.meeting(date(2026, 11, 19)), "Visit", ReportSection.FOLLOW_UP)
        self.item(self.meeting(date(2026, 12, 10)), "In the future")
        self.assertEqual(0, self.run_backfill())
        self.assertEqual([], self.requests())

    def test_the_windows_first_day_is_included(self) -> None:
        self.item(self.meeting(SINCE), "On the first Sunday")
        self.assertEqual(1, self.run_backfill())

    def test_an_item_already_linked_is_skipped(self) -> None:
        item = self.item(self.meeting(date(2026, 11, 26)), "Healing")
        linked = self.request(self.lena, group=self.g1)
        item.prayer_request_id = linked.id
        self.db.flush()
        self.assertEqual(0, self.run_backfill())
        self.assertEqual([linked.id], [r.id for r in self.requests()])
