"""Leader activity against a real database (insights spec, Part 2, rules 22-29).

Needs `CARE_TEST_DATABASE_URL`, like the care tests (see `care_db_support.py`); skipped without it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from care_db_support import CareDbTestCase

from membership_management.data.care.models import CareLogStatus, CareLogVisibility
from membership_management.data.insights.activity_services import GroupNotReachableError, leader_activity
from membership_management.data.small_groups.access_rules import SmallGroupScope
from membership_management.data.small_groups.models import (
    ReportConversation,
    ReportConversationComment,
    ReportSection,
    ReportStatus,
    SmallGroupMember,
    SmallGroupNoMeetingWeek,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupReportItem,
    SmallGroupRole,
)

if TYPE_CHECKING:
    from membership_management.data.care.access_rules import CareLogViewer
    from membership_management.data.insights.activity_results import Activity, GroupActivity, LeaderActivity
    from membership_management.data.members.models import Member

TODAY = date(2026, 12, 4)  # a Friday
TZ = "America/Managua"
TUESDAY = 2


def at(day: date, hour: int = 18) -> datetime:
    """A moment on `day` (the church's midday, since Managua is UTC-6)."""
    return datetime.combine(day, time(hour), UTC)


class ActivityDbTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.elder = self.member("Erin Elder", "user-elder")
        self.leader = self.member("Lena Leader", "user-leader")
        self.grp = self.group("G1", [], leader=self.leader)
        self.grp.meeting_day = TUESDAY
        self.db.flush()

    # --- fixtures ---------------------------------------------------------------------------------------

    def report(
        self,
        meeting: date,
        *,
        held: bool = True,
        days: int = 1,
        week: SmallGroupNoMeetingWeek | None = None,
        observations: tuple[str | None, ...] = (),
        items: int = 0,
        group_id: int | None = None,
    ) -> SmallGroupReport:
        report = SmallGroupReport(
            small_group_id=group_id or self.grp.id,
            meeting_date=meeting,
            held=held,
            not_held_reason=None if held else "no one could come",
            status=ReportStatus.SUBMITTED,
            started_by_member_id=self.leader.id,
            submitted_by_member_id=self.leader.id,
            submitted_at=at(meeting + timedelta(days=days)),
            no_meeting_week_id=week.id if week else None,
        )
        report.attendances = [
            SmallGroupReportAttendance(
                member_id=self.attendee(i).id, attended_group=True, attended_church=True, observation=text
            )
            for i, text in enumerate(observations)
        ]
        self.db.add(report)
        self.db.flush()
        for position in range(items):
            self.db.add(
                SmallGroupReportItem(
                    report_id=report.id, section=ReportSection.PRAYER, position=position, text="pray"
                )
            )
        self.db.flush()
        return report

    def attendee(self, i: int) -> Member:
        if not hasattr(self, "_attendees"):
            self._attendees: list[Member] = []
        while len(self._attendees) <= i:
            self._attendees.append(self.member(f"Attendee {len(self._attendees)}"))
        return self._attendees[i]

    def thread(self, report: SmallGroupReport, about: Member) -> ReportConversation:
        thread = ReportConversation(
            report_id=report.id,
            member_id=about.id,
            created_by_user_id="user-elder",
            created_at=at(report.meeting_date),
            last_comment_at=at(report.meeting_date),
            last_comment_side="elders",
            last_comment_user_id="user-elder",
            last_activity_at=at(report.meeting_date),
        )
        self.db.add(thread)
        self.db.flush()
        return thread

    def comment(
        self, thread: ReportConversation, author: Member, side: str, when: datetime, *, deleted: bool = False
    ) -> None:
        self.db.add(
            ReportConversationComment(
                conversation_id=thread.id,
                author_user_id=author.user_id or f"user-{author.id}",
                author_member_id=author.id,
                side=side,
                body="hello",
                created_at=when,
                deleted_at=when if deleted else None,
            )
        )
        self.db.flush()

    def elder_view(self) -> CareLogViewer:
        return replace(
            self.viewer(self.elder, sees_all=True, care_all=True, care_view=True), members_full=True
        )

    def leader_view(self) -> CareLogViewer:
        return self.viewer(self.leader, group_ids=[self.grp.id], care_view=True)

    def activity(self, *, full: bool = True, weeks: int = 8, group_id: int | None = None) -> Activity:
        viewer = self.elder_view() if full else self.leader_view()
        scope = SmallGroupScope(
            full=full, group_ids=frozenset() if full else frozenset({self.grp.id}), member_id=viewer.member_id
        )
        return leader_activity(
            self.db,
            viewer=viewer,
            scope=scope,
            observation_groups=None if full else frozenset({self.grp.id}),
            today=TODAY,
            church_timezone=TZ,
            weeks=weeks,
            group_id=group_id,
            only_member_id=None if full else self.leader.id,
        )

    def mine(self, result: Activity | None = None) -> GroupActivity:
        groups = (result or self.activity()).groups
        return next(g for g in groups if g.group_id == self.grp.id)

    def leader_row(self, result: Activity | None = None) -> LeaderActivity:
        return next(x for x in (result or self.activity()).leaders if x.member_id == self.leader.id)

    # --- rule 24: reports --------------------------------------------------------------------------------

    def file_two_months(self) -> None:
        """Tuesdays Oct 13 .. Dec 1 (8 meetings). Nov 24 is a church-wide no meeting, Nov 10 isn't filed,
        Nov 3 is the leader's own no meeting."""
        week = SmallGroupNoMeetingWeek(
            week_start=date(2026, 11, 22), reason="holiday", created_by_member_id=self.elder.id
        )
        self.db.add(week)
        self.db.flush()
        self.report(date(2026, 12, 1), days=1, observations=("sick", "  ", None), items=2)
        self.report(date(2026, 11, 24), held=False, days=0, week=week)
        self.report(date(2026, 11, 17), days=3, observations=("travels",), items=4)
        self.report(date(2026, 11, 3), held=False, days=1)
        self.report(date(2026, 10, 27), days=1)
        self.report(date(2026, 10, 20), days=2)
        self.report(date(2026, 10, 13), days=1)

    def test_reports_expected_filed_not_held_not_filed_with_a_church_wide_no_meeting(self) -> None:
        self.file_two_months()
        reports = self.mine().reports
        # 8 meetings minus the church-wide week; Nov 10 is the one not filed.
        self.assertEqual((7, 5, 1, 1), (reports.expected, reports.filed, reports.not_held, reports.not_filed))

    def test_days_to_submit_and_notes_per_report(self) -> None:
        self.file_two_months()
        reports = self.mine().reports
        # Filed and not held: 1, 3, 1, 1, 2, 1 days, so the median is 1 and five of six are within 2 days.
        self.assertEqual(1, reports.median_days_to_submit)
        self.assertEqual(0.83, reports.submitted_within_2_days_share)
        # Held reports: two with notes (one and two items) among five.
        self.assertEqual(0.4, reports.observations_per_report)
        self.assertEqual(1.2, reports.items_per_report)

    def test_the_period_decides_which_meetings_count(self) -> None:
        self.file_two_months()
        four_weeks = self.activity(weeks=4)
        # Nov 10 .. Dec 1: Nov 10 (not filed), Nov 17, Nov 24 (church-wide) and Dec 1.
        group = self.mine(four_weeks).reports
        self.assertEqual((3, 2, 0, 1), (group.expected, group.filed, group.not_held, group.not_filed))
        self.assertEqual(date(2026, 11, 6), four_weeks.first_day)

    def test_a_meeting_without_a_leader_that_day_is_not_expected(self) -> None:
        other = self.group("G2", [])
        other.meeting_day = TUESDAY
        self.db.add(
            SmallGroupMember.for_group(
                other, member_id=self.leader.id, role=SmallGroupRole.LEADER, joined_at=date(2026, 11, 20)
            )
        )
        self.db.flush()
        (group,) = self.activity(group_id=other.id).groups
        # Leading since Nov 20: Nov 24 and Dec 1 only.
        self.assertEqual(2, group.reports.expected)

    def test_a_group_without_reports_has_null_numbers(self) -> None:
        reports = self.mine().reports
        self.assertEqual(8, reports.expected)
        self.assertEqual(8, reports.not_filed)
        self.assertIsNone(reports.median_days_to_submit)
        self.assertIsNone(reports.observations_per_report)

    # --- rule 25: conversations --------------------------------------------------------------------------

    def test_median_reply_hours_and_unanswered(self) -> None:
        report = self.report(date(2026, 12, 1), observations=("sick",))
        about = self.attendee(0)
        first = self.thread(report, about)
        self.comment(first, self.elder, "elders", at(date(2026, 12, 2), 12))
        self.comment(first, self.leader, "leaders", at(date(2026, 12, 2), 22))  # 10 h later
        second = self.thread(report, self.member("Someone Else"))
        self.comment(second, self.elder, "elders", at(date(2026, 12, 2), 12))
        self.comment(second, self.leader, "leaders", at(date(2026, 12, 3), 12))  # 24 h later
        third = self.thread(report, self.member("Third Person"))
        self.comment(third, self.elder, "elders", at(date(2026, 12, 2), 12))  # never answered
        deleted = self.thread(report, self.member("Fourth Person"))
        self.comment(deleted, self.elder, "elders", at(date(2026, 12, 2), 12), deleted=True)
        before_period = self.thread(report, self.member("Fifth Person"))
        self.comment(before_period, self.elder, "elders", at(date(2026, 9, 1)))
        conversations = self.mine().conversations
        self.assertEqual(17.0, conversations.median_reply_hours)
        self.assertEqual(1, conversations.unanswered)

    def test_a_leaders_comment_before_the_elder_one_is_not_a_reply(self) -> None:
        report = self.report(date(2026, 12, 1))
        thread = self.thread(report, self.attendee(0))
        self.comment(thread, self.leader, "leaders", at(date(2026, 12, 2), 10))
        self.comment(thread, self.elder, "elders", at(date(2026, 12, 2), 12))
        conversations = self.mine().conversations
        self.assertIsNone(conversations.median_reply_hours)
        self.assertEqual(1, conversations.unanswered)

    # --- rule 26: people reached -----------------------------------------------------------------------

    def join(self, member: Member) -> None:
        self.db.add(
            SmallGroupMember.for_group(
                self.grp, member_id=member.id, role=SmallGroupRole.MEMBER, joined_at=date(2026, 1, 1)
            )
        )
        self.db.flush()

    def test_people_reached_counts_touches_in_the_period_the_viewer_sees(self) -> None:
        noted, elders_only, silent, old_touch = (self.member(n) for n in ("Noted", "Elder", "Silent", "Old"))
        for person in (noted, elders_only, silent, old_touch):
            self.join(person)
        self.entry(self.leader, [noted], occurred_on=TODAY - timedelta(days=10))
        self.entry(
            self.elder,
            [elders_only],
            visibility=CareLogVisibility.PRIVATE,
            occurred_on=TODAY - timedelta(days=10),
        )
        self.entry(self.leader, [old_touch], occurred_on=TODAY - timedelta(days=90))
        # A planned entry and one dated today (the period ends yesterday) are not touches in the period.
        self.entry(self.leader, [silent], status=CareLogStatus.PLANNED, occurred_on=TODAY - timedelta(days=3))
        self.entry(self.leader, [silent], occurred_on=TODAY)
        elder_sees = self.mine(self.activity(full=True)).people_reached
        leader_sees = self.mine(self.activity(full=False)).people_reached
        self.assertEqual((2, 4), (elder_sees.reached, elder_sees.roster))
        # The elders-only visit is invisible to the leader (rule 2, care rule 19).
        self.assertEqual((1, 4), (leader_sees.reached, leader_sees.roster))

    def test_leaders_are_not_part_of_the_roster(self) -> None:
        self.join(self.member("Plain Member"))
        self.assertEqual(1, self.mine().people_reached.roster)

    # --- reach ------------------------------------------------------------------------------------------

    def test_group_id_outside_the_reach_is_refused(self) -> None:
        other = self.group("G2", [], leader=self.member("Other Leader"))
        with self.assertRaises(GroupNotReachableError):
            self.activity(full=False, group_id=other.id)
        with self.assertRaises(GroupNotReachableError):
            self.activity(full=True, group_id=999_999_999)

    def test_a_closed_group_is_not_listed(self) -> None:
        closed = self.group("G3", [], leader=self.member("Gone Leader"))
        closed.closed_at = date(2026, 6, 1)
        self.db.flush()
        self.assertNotIn(closed.id, [g.group_id for g in self.activity().groups])
        with self.assertRaises(GroupNotReachableError):
            self.activity(full=True, group_id=closed.id)
