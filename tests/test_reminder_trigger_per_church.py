"""The weekly reminder trigger walks the churches, each by its own timezone, day and time
(multi-tenancy spec, rule 20)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from unittest.mock import patch

from care_db_support import CareDbTestCase
from sqlalchemy import select

from membership_management.data.churches.services import upsert_church
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.small_groups.models import ReportReminderRun
from membership_management.data.tenancy import ChurchContext, use_church
from membership_management.worker import reminder_trigger
from membership_management.worker.reminder_trigger import trigger_report_reminder

# Saturday 2026-12-12 14:30 UTC: 08:30 in Managua (UTC-6), 23:30 in Tokyo (UTC+9).
NOW = datetime(2026, 12, 12, 14, 30, tzinfo=UTC)


class ReminderTriggerPerChurchTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        enabled = SimpleNamespace(report_reminder_emails_enabled=True)
        patcher = patch.object(reminder_trigger, "notification_settings", enabled)
        patcher.start()
        self.addCleanup(patcher.stop)
        tokyo = upsert_church(
            self.db,
            "petra-tokyo",
            timezone="Asia/Tokyo",
            guest_groups_enabled=False,
            report_reminder_day=6,
            report_reminder_time=time(8, 0),
        )
        self.tokyo = ChurchContext.of(tokyo)

    def test_each_church_is_judged_by_its_own_clock(self) -> None:
        self.assertTrue(trigger_report_reminder(self.db, self.church, NOW))
        self.assertFalse(trigger_report_reminder(self.db, self.tokyo, NOW))

    def test_the_event_and_the_run_belong_to_the_church_that_triggered(self) -> None:
        trigger_report_reminder(self.db, self.church, NOW)
        runs = self.db.execute(select(ReportReminderRun.church_id, ReportReminderRun.week_start)).all()
        self.assertEqual([("petra-managua", date(2026, 12, 6))], [tuple(r) for r in runs])
        with use_church(self.tokyo):
            self.assertEqual([], list(self.db.scalars(select(OutboxEvent))))
        self.assertEqual(["petra-managua"], list(self.db.scalars(select(OutboxEvent.church_id))))

    def test_each_church_triggers_once_a_week_and_the_others_run_does_not_block_it(self) -> None:
        self.assertTrue(trigger_report_reminder(self.db, self.church, NOW))
        self.assertFalse(trigger_report_reminder(self.db, self.church, NOW))
        # Tokyo's own Saturday 08:00 is Friday 23:00 UTC: its window is its own.
        tokyo_morning = datetime(2026, 12, 12, 0, 30, tzinfo=UTC)  # 09:30 in Tokyo
        self.assertTrue(trigger_report_reminder(self.db, self.tokyo, tokyo_morning))
        self.assertFalse(trigger_report_reminder(self.db, self.tokyo, tokyo_morning))
        with use_church(self.tokyo):
            self.assertEqual(1, len(list(self.db.scalars(select(ReportReminderRun)))))
