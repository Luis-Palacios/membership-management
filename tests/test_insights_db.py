"""People to check on against a real database (insights spec rules 2, 3, 7, 10; care rule 19).

Needs `CARE_TEST_DATABASE_URL`, like the care tests (see `care_db_support.py`); skipped without it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from care_db_support import CareDbTestCase

from membership_management.data.care.models import CareLogVisibility
from membership_management.data.insights.services import people_to_check_on
from membership_management.data.small_groups.access_rules import SmallGroupScope
from membership_management.data.small_groups.models import (
    ReportStatus,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupRole,
)

if TYPE_CHECKING:
    from membership_management.data.care.access_rules import CareLogViewer
    from membership_management.data.insights.results import PersonItem
    from membership_management.data.members.models import Member

TODAY = date(2026, 12, 4)
TZ = "America/Managua"


class InsightsDbTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.elder = self.member("Erin Elder", "user-elder")
        self.leader = self.member("Lena Leader", "user-leader")
        self.grp = self.group("G1", [], leader=self.leader)

    # --- fixtures ---------------------------------------------------------------------------------------

    def join(self, member: Member, days_ago: int, role: SmallGroupRole = SmallGroupRole.MEMBER) -> None:
        self.db.add(
            SmallGroupMember.for_group(
                self.grp, member_id=member.id, role=role, joined_at=TODAY - timedelta(days=days_ago)
            )
        )
        self.db.flush()

    def report(self, meeting: date, attended: dict[Member, bool]) -> SmallGroupReport:
        report = SmallGroupReport(
            small_group_id=self.grp.id,
            meeting_date=meeting,
            status=ReportStatus.SUBMITTED,
            started_by_member_id=self.leader.id,
            submitted_by_member_id=self.leader.id,
            submitted_at=datetime.combine(meeting, datetime.min.time(), UTC) + timedelta(hours=30),
        )
        report.attendances = [
            SmallGroupReportAttendance(member_id=m.id, attended_group=went, attended_church=True)
            for m, went in attended.items()
        ]
        self.db.add(report)
        self.db.flush()
        return report

    def elder_view(self) -> CareLogViewer:
        return replace(
            self.viewer(self.elder, sees_all=True, care_all=True, care_view=True), members_full=True
        )

    def leader_view(self) -> CareLogViewer:
        return self.viewer(self.leader, group_ids=[self.grp.id], care_view=True)

    def items(self, viewer: CareLogViewer, *, full: bool) -> dict[str, PersonItem]:
        scope = SmallGroupScope(
            full=full, group_ids=frozenset() if full else frozenset({self.grp.id}), member_id=viewer.member_id
        )
        result = people_to_check_on(
            self.db,
            viewer=viewer,
            scope=scope,
            observation_groups=None if full else frozenset({self.grp.id}),
            today=TODAY,
            church_timezone=TZ,
            group_id=self.grp.id,
        )
        return {item.name: item for item in result.items}

    # --- rule 2 / care rule 19: only the touches the viewer can see --------------------------------------

    def test_an_elders_only_entry_is_no_touch_for_the_leader(self) -> None:
        newcomer = self.member("Nora New")
        self.join(newcomer, 10)
        self.entry(
            self.elder,
            [newcomer],
            visibility=CareLogVisibility.PRIVATE,
            occurred_on=TODAY - timedelta(days=3),
        )
        leader_sees = self.items(self.leader_view(), full=False)
        elder_sees = self.items(self.elder_view(), full=True)
        self.assertEqual(["new"], [r.kind for r in leader_sees["Nora New"].reasons])
        self.assertIsNone(leader_sees["Nora New"].last_touch)  # nothing hints the entry exists
        self.assertNotIn("Nora New", elder_sees)

    def test_a_shared_entry_is_a_touch_for_both(self) -> None:
        newcomer = self.member("Nora New")
        self.join(newcomer, 10)
        self.entry(self.leader, [newcomer], occurred_on=TODAY - timedelta(days=3))
        self.assertNotIn("Nora New", self.items(self.leader_view(), full=False))
        self.assertNotIn("Nora New", self.items(self.elder_view(), full=True))

    def test_an_elders_only_entry_leaves_the_person_quiet_for_the_leader_only(self) -> None:
        regular = self.member("Quincy Quiet")
        self.join(regular, 200)
        for weeks in range(1, 5):
            self.report(TODAY - timedelta(days=3 + 7 * weeks), {regular: True})
        self.entry(
            self.elder, [regular], visibility=CareLogVisibility.PRIVATE, occurred_on=TODAY - timedelta(days=5)
        )
        leader_sees = self.items(self.leader_view(), full=False)
        self.assertEqual(["quiet"], [r.kind for r in leader_sees["Quincy Quiet"].reasons])
        self.assertNotIn("Quincy Quiet", self.items(self.elder_view(), full=True))

    # --- rule 10: checked on ---------------------------------------------------------------------------

    def missed_three(self) -> tuple[Member, date]:
        absent = self.member("Marco Missed")
        self.join(absent, 200)
        dates = [TODAY - timedelta(days=3 + 7 * weeks) for weeks in range(3)]  # newest first
        for meeting in dates:
            self.report(meeting, {absent: False})
        return absent, dates[0]

    def test_a_done_call_after_the_latest_miss_checks_the_row_on_for_the_leader(self) -> None:
        absent, latest = self.missed_three()
        row = self.items(self.leader_view(), full=False)["Marco Missed"]
        self.assertIsNone(row.checked_on)
        self.assertEqual(3, row.reasons[0].count)
        entry = self.entry(self.leader, [absent], occurred_on=latest)
        checked = self.items(self.leader_view(), full=False)["Marco Missed"].checked_on
        self.assertIsNotNone(checked)
        self.assertEqual(
            ("careLog", entry.id, "call", "Lena Leader"),
            (checked.via, checked.entry_id, checked.kind, checked.by_name) if checked else None,
        )

    def test_an_entry_before_the_latest_miss_does_not_check_it_on(self) -> None:
        absent, latest = self.missed_three()
        self.entry(self.leader, [absent], occurred_on=latest - timedelta(days=1))
        self.assertIsNone(self.items(self.leader_view(), full=False)["Marco Missed"].checked_on)

    def test_an_elders_only_call_checks_the_row_on_for_the_elder_not_the_leader(self) -> None:
        absent, latest = self.missed_three()
        self.entry(self.elder, [absent], visibility=CareLogVisibility.PRIVATE, occurred_on=latest)
        self.assertIsNone(self.items(self.leader_view(), full=False)["Marco Missed"].checked_on)
        self.assertIsNotNone(self.items(self.elder_view(), full=True)["Marco Missed"].checked_on)

    # --- a role change is not a new join ---------------------------------------------------------------

    def test_a_co_leader_set_back_to_member_is_not_new(self) -> None:
        veteran = self.member("Vera Veteran")
        self.db.add(
            SmallGroupMember.for_group(
                self.grp,
                member_id=veteran.id,
                role=SmallGroupRole.CO_LEADER,
                joined_at=TODAY - timedelta(days=1000),
                left_at=TODAY - timedelta(days=10),
            )
        )
        self.join(veteran, 10)
        # She is on a missed streak, and the "since joining" cut goes back to the start of her stay.
        for weeks in range(3):
            self.report(TODAY - timedelta(days=3 + 7 * weeks), {veteran: False})
        self.report(TODAY - timedelta(days=3 + 7 * 3), {veteran: True})
        row = self.items(self.leader_view(), full=False)["Vera Veteran"]
        self.assertEqual(["missedMeetings"], [r.kind for r in row.reasons])
        self.assertEqual(TODAY - timedelta(days=3 + 7 * 3), row.reasons[0].last_attended)

    def test_leaving_and_coming_back_is_a_new_join(self) -> None:
        returner = self.member("Rita Returned")
        self.db.add(
            SmallGroupMember.for_group(
                self.grp,
                member_id=returner.id,
                joined_at=TODAY - timedelta(days=400),
                left_at=TODAY - timedelta(days=100),
            )
        )
        self.join(returner, 10)
        self.assertEqual(
            ["new"], [r.kind for r in self.items(self.leader_view(), full=False)["Rita Returned"].reasons]
        )
