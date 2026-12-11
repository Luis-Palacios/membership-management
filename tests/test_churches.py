"""The `churches` table: the seeded Petra Managua row, and create or update (multi-tenancy spec, rule 20)."""

from datetime import time

from care_db_support import CareDbTestCase

from membership_management.data.churches.models import Church
from membership_management.data.churches.services import (
    InvalidTimezoneError,
    is_valid_timezone,
    list_churches,
    upsert_church,
)


class ChurchesTestCase(CareDbTestCase):
    def upsert(self, church_id: str, *, timezone: str = "America/Mexico_City", day: int = 5) -> Church:
        return upsert_church(
            self.db,
            church_id,
            timezone=timezone,
            guest_groups_enabled=True,
            report_reminder_day=day,
            report_reminder_time=time(9, 30),
        )

    def test_petra_managua_is_seeded(self) -> None:
        church = self.db.get_one(Church, "petra-managua")
        self.assertEqual("America/Managua", church.timezone)
        self.assertEqual(6, church.report_reminder_day)

    def test_upsert_creates_then_updates(self) -> None:
        created = self.upsert("petra-sur")
        self.assertEqual("America/Mexico_City", created.timezone)
        self.assertTrue(created.guest_groups_enabled)
        self.assertEqual(time(9, 30), created.report_reminder_time)
        self.assertEqual(["petra-managua", "petra-sur"], [c.id for c in list_churches(self.db)])

        updated = self.upsert("petra-sur", day=7)
        self.assertEqual(7, updated.report_reminder_day)
        self.assertEqual(2, len(list_churches(self.db)))

    def test_an_unknown_timezone_is_refused(self) -> None:
        with self.assertRaises(InvalidTimezoneError):
            self.upsert("petra-sur", timezone="Mars/Olympus")

    def test_is_valid_timezone(self) -> None:
        self.assertTrue(is_valid_timezone("America/Managua"))
        self.assertFalse(is_valid_timezone("nowhere"))
        self.assertFalse(is_valid_timezone(""))
