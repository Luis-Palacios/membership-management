"""Leader activity against a real database (insights spec, Part 2, rules 22-29).

Needs `CARE_TEST_DATABASE_URL`, like the care tests (see `care_db_support.py`); skipped without it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient

from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.care.models import CareLogStatus, CareLogVisibility, CareStatus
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


class ActivityFixtures(CareDbTestCase):
    """The rows the activity tests share: an elder, a leader and a group that meets on Tuesdays."""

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

    def join(self, member: Member) -> None:
        self.db.add(
            SmallGroupMember.for_group(
                self.grp, member_id=member.id, role=SmallGroupRole.MEMBER, joined_at=date(2026, 1, 1)
            )
        )
        self.db.flush()

    def leader_row(self, result: Activity | None = None) -> LeaderActivity:
        return next(x for x in (result or self.activity()).leaders if x.member_id == self.leader.id)


class ActivityDbTest(ActivityFixtures):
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

    # --- rule 23: who is counted -------------------------------------------------------------------------

    def test_leaders_are_the_active_leaders_and_co_leaders_of_open_groups(self) -> None:
        co = self.member("Cora Co-leader")
        former = self.member("Fred Former")
        self.db.add(
            SmallGroupMember.for_group(
                self.grp, member_id=co.id, role=SmallGroupRole.CO_LEADER, joined_at=date(2026, 3, 1)
            )
        )
        self.db.add(
            SmallGroupMember.for_group(
                self.grp,
                member_id=former.id,
                role=SmallGroupRole.LEADER,
                joined_at=date(2025, 1, 1),
                left_at=date(2026, 2, 1),
            )
        )
        self.join(self.member("Plain Member"))
        self.db.flush()
        result = self.activity()
        self.assertEqual(["Cora Co-leader", "Lena Leader"], [x.name for x in result.leaders])
        self.assertEqual(
            [("Cora Co-leader", SmallGroupRole.CO_LEADER), ("Lena Leader", SmallGroupRole.LEADER)],
            [(x.name, x.role) for x in self.mine(result).leaders],
        )
        self.assertEqual([self.grp.id], self.leader_row(result).group_ids)

    def test_my_activity_is_the_caller_only(self) -> None:
        co = self.member("Cora Co-leader")
        self.db.add(
            SmallGroupMember.for_group(
                self.grp, member_id=co.id, role=SmallGroupRole.CO_LEADER, joined_at=date(2026, 3, 1)
            )
        )
        self.db.flush()
        mine = self.activity(full=False)
        self.assertEqual(["Lena Leader"], [x.name for x in mine.leaders])
        self.assertEqual(["Lena Leader"], [x.name for g in mine.groups for x in g.leaders])
        # A group they don't lead isn't theirs.
        self.group("Other", [], leader=self.member("Other Leader"))
        self.assertEqual([self.grp.id], [g.group_id for g in self.activity(full=False).groups])

    # --- rule 27: care log ---------------------------------------------------------------------------

    def test_care_log_wrote_took_part_and_plans(self) -> None:
        about = self.attendee(0)
        in_period = TODAY - timedelta(days=10)
        self.entry(self.leader, [about], occurred_on=in_period)
        self.entry(self.leader, [about], occurred_on=in_period - timedelta(days=1))
        self.entry(self.leader, [about], occurred_on=in_period, deleted=True)
        self.entry(self.leader, [about], occurred_on=TODAY - timedelta(days=90))  # before the period
        self.entry(self.leader, [about], occurred_on=TODAY)  # the period ends yesterday
        # An elder's entry naming the leader in "with whom" counts as took part, whoever may read it.
        self.entry(
            self.elder,
            [about],
            participants=[self.leader],
            visibility=CareLogVisibility.PRIVATE,
            occurred_on=in_period,
        )
        # Plans dated in the period: one completed, one cancelled, one still planned (past due).
        completed = self.entry(self.leader, [about], occurred_on=in_period)
        completed.completed_at = at(in_period)
        self.entry(self.leader, [about], status=CareLogStatus.CANCELLED, occurred_on=in_period)
        self.entry(self.leader, [about], status=CareLogStatus.PLANNED, occurred_on=in_period)
        # A plan for the future is not in the period.
        self.entry(self.leader, [about], status=CareLogStatus.PLANNED, occurred_on=TODAY + timedelta(days=3))
        self.db.flush()
        row = self.leader_row()
        self.assertEqual(3, row.wrote)  # two entries and the completed plan
        self.assertEqual(1, row.took_part)
        self.assertEqual((1, 1, 1), (row.plans.done, row.plans.cancelled, row.plans.past_due))

    def test_the_leader_sees_their_own_numbers_the_same_way(self) -> None:
        about = self.attendee(0)
        self.entry(self.leader, [about], occurred_on=TODAY - timedelta(days=5))
        self.entry(
            self.elder,
            [about],
            participants=[self.leader],
            visibility=CareLogVisibility.PRIVATE,
            occurred_on=TODAY - timedelta(days=5),
        )
        row = self.leader_row(self.activity(full=False))
        self.assertEqual((1, 1), (row.wrote, row.took_part))

    # --- rule 28: conversations ------------------------------------------------------------------------

    def test_conversation_comments_are_the_leaders_side_ones_they_wrote(self) -> None:
        report = self.report(date(2026, 12, 1))
        thread = self.thread(report, self.attendee(0))
        other = self.thread(report, self.member("Someone Else"))
        self.comment(thread, self.leader, "leaders", at(date(2026, 12, 2)))
        self.comment(other, self.leader, "leaders", at(date(2026, 12, 3)))
        self.comment(thread, self.leader, "leaders", at(date(2026, 12, 3)), deleted=True)
        self.comment(thread, self.leader, "leaders", at(date(2026, 9, 3)))  # before the period
        self.comment(thread, self.elder, "elders", at(date(2026, 12, 2)))  # not a leader's comment
        self.assertEqual(2, self.leader_row().conversation_comments)

    def test_conversation_comments_count_only_threads_the_viewer_may_read(self) -> None:
        # A viewer with every group in scope but only one in its observation audience (rule 2).
        other = self.group("Other", [], leader=self.member("Other Leader"))
        mine = self.thread(self.report(date(2026, 12, 1)), self.attendee(0))
        theirs = self.thread(self.report(date(2026, 12, 1), group_id=other.id), self.member("Someone Else"))
        self.comment(mine, self.leader, "leaders", at(date(2026, 12, 2)))
        self.comment(theirs, self.leader, "leaders", at(date(2026, 12, 2)))
        self.assertEqual(2, self.leader_row().conversation_comments)
        result = leader_activity(
            self.db,
            viewer=self.elder_view(),
            scope=SmallGroupScope(full=True, group_ids=frozenset(), member_id=self.elder.id),
            observation_groups=frozenset({self.grp.id}),
            today=TODAY,
            church_timezone=TZ,
        )
        self.assertEqual(1, self.leader_row(result).conversation_comments)

    # --- rule 29: cares ---------------------------------------------------------------------------------

    def test_cares_owned_and_overdue(self) -> None:
        about = self.attendee(0)
        self.care(self.elder, [about], owners=[self.leader], check_in=TODAY - timedelta(days=2))
        self.care(self.elder, [about], owners=[self.leader], check_in=TODAY)  # due, not overdue
        self.care(
            self.elder,
            [about],
            owners=[self.leader],
            check_in=TODAY - timedelta(days=9),
            status=CareStatus.MONITORING,
        )
        self.care(self.elder, [about], owners=[self.leader], status=CareStatus.CLOSED)
        self.care(self.elder, [about], owners=[self.elder], check_in=TODAY - timedelta(days=2))
        row = self.leader_row()
        self.assertEqual((3, 2), (row.cares_owned, row.cares_overdue))
        mine = self.leader_row(self.activity(full=False))
        self.assertEqual((3, 2), (mine.cares_owned, mine.cares_overdue))


ELDER_PERMS = {
    "smallGroups": ["view", "all"],
    "smallGroupReports": ["view", "viewObservations"],
    "careLog": ["view", "all", "create"],
    "care": ["view", "all"],
    "members": ["view", "all"],
}
LEADER_PERMS = {
    "smallGroups": ["view"],
    "smallGroupReports": ["view"],
    "careLog": ["view", "create"],
    "care": ["view", "create", "update"],
    "members": ["view"],
}


class ActivityRouteTest(ActivityFixtures):
    """The two routes through `TestClient`, with the claims overridden."""

    def setUp(self) -> None:
        super().setUp()
        self.claims = AuthClaims(sub="user-elder", church="petra-managua", perms=ELDER_PERMS)
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        patcher = patch("membership_management.api.routers.insights.church_today", return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        super().tearDown()

    def as_leader(self, sub: str = "user-leader") -> None:
        self.claims = AuthClaims(sub=sub, church="petra-managua", perms=LEADER_PERMS)

    def test_an_elder_gets_every_group_and_leader_in_the_contract_shape(self) -> None:
        response = self.client.get("/insights/leader-activity?weeks=8")
        self.assertEqual(200, response.status_code)
        body = response.json()
        self.assertEqual(("2026-10-09", "2026-12-03", 8), (body["from"], body["to"], body["weeks"]))
        group = next(g for g in body["groups"] if g["smallGroup"]["id"] == self.grp.id)
        self.assertEqual(
            {"id": self.leader.id, "name": "Lena Leader", "role": "leader"},
            {
                "id": group["leaders"][0]["memberId"],
                "name": group["leaders"][0]["name"],
                "role": group["leaders"][0]["role"],
            },
        )
        self.assertEqual(
            {
                "expected",
                "filed",
                "notHeld",
                "notFiled",
                "medianDaysToSubmit",
                "submittedWithin2DaysShare",
                "observationsPerReport",
                "itemsPerReport",
            },
            set(group["reports"]),
        )
        self.assertEqual({"medianReplyHours", "unanswered"}, set(group["conversations"]))
        self.assertEqual({"reached", "roster"}, set(group["peopleReached"]))
        leader = next(x for x in body["leaders"] if x["member"]["id"] == self.leader.id)
        self.assertEqual(["careLog", "cares", "conversationComments", "groupIds", "member"], sorted(leader))
        self.assertEqual({"wrote", "tookPart", "plans"}, set(leader["careLog"]))
        self.assertEqual({"done", "cancelled", "pastDue"}, set(leader["careLog"]["plans"]))

    def test_weeks_defaults_to_8_and_only_4_8_12_26_are_allowed(self) -> None:
        self.assertEqual(8, self.client.get("/insights/leader-activity").json()["weeks"])
        for weeks in (4, 12, 26):
            self.assertEqual(200, self.client.get(f"/insights/leader-activity?weeks={weeks}").status_code)
        for weeks in ("5", "0", "-8", "x"):
            response = self.client.get(f"/insights/leader-activity?weeks={weeks}")
            self.assertEqual(422, response.status_code, weeks)
            self.assertIn("weeks", str(response.json()["detail"]))

    def test_group_id_filters_and_an_unknown_one_is_404_group(self) -> None:
        self.group("Other", [], leader=self.member("Other Leader"))
        body = self.client.get(f"/insights/leader-activity?groupId={self.grp.id}").json()
        self.assertEqual([self.grp.id], [g["smallGroup"]["id"] for g in body["groups"]])
        # The filter narrows `leaders` too (the boards' rules note), each to that group alone.
        self.assertEqual([self.leader.id], [x["member"]["id"] for x in body["leaders"]])
        self.assertEqual([[self.grp.id]], [x["groupIds"] for x in body["leaders"]])
        response = self.client.get("/insights/leader-activity?groupId=999999999")
        self.assertEqual(404, response.status_code)
        self.assertIn("group", response.json()["detail"])

    def test_only_small_groups_all_may_read_leader_activity(self) -> None:
        self.as_leader()
        self.assertEqual(403, self.client.get("/insights/leader-activity").status_code)
        self.claims = AuthClaims(sub="user-elder", church="petra-managua", perms={})
        self.assertEqual(403, self.client.get("/insights/leader-activity").status_code)

    # --- my activity ------------------------------------------------------------------------------------

    def test_a_leader_gets_their_own_groups_and_themselves_only(self) -> None:
        co = self.member("Cora Co-leader")
        self.db.add(
            SmallGroupMember.for_group(
                self.grp, member_id=co.id, role=SmallGroupRole.CO_LEADER, joined_at=date(2026, 3, 1)
            )
        )
        self.group("Other", [], leader=self.member("Other Leader"))
        self.as_leader()
        response = self.client.get("/insights/my-activity?weeks=12")
        self.assertEqual(200, response.status_code)
        body = response.json()
        self.assertEqual(12, body["weeks"])
        self.assertEqual([self.grp.id], [g["smallGroup"]["id"] for g in body["groups"]])
        self.assertEqual(["Lena Leader"], [x["name"] for x in body["groups"][0]["leaders"]])
        self.assertEqual(["Lena Leader"], [x["member"]["name"] for x in body["leaders"]])

    def test_a_deacon_leading_a_group_gets_theirs(self) -> None:
        deacon = self.member("Dan Deacon", "user-deacon")
        group = self.group("Deacons' group", [], leader=deacon)
        self.claims = AuthClaims(sub="user-deacon", church="petra-managua", perms=LEADER_PERMS)
        body = self.client.get("/insights/my-activity").json()
        self.assertEqual([group.id], [g["smallGroup"]["id"] for g in body["groups"]])
        self.assertEqual([deacon.id], [x["member"]["id"] for x in body["leaders"]])

    def test_full_roles_and_roles_without_small_group_access_are_403(self) -> None:
        self.assertEqual(403, self.client.get("/insights/my-activity").status_code)  # the elder
        self.claims = AuthClaims(sub="user-leader", church="petra-managua", perms={})
        self.assertEqual(403, self.client.get("/insights/my-activity").status_code)

    def test_a_leader_without_a_linked_member_is_409_member(self) -> None:
        self.as_leader(sub="user-nobody")
        response = self.client.get("/insights/my-activity")
        self.assertEqual(409, response.status_code)
        self.assertIn("member", response.json()["detail"])

    def test_a_scoped_user_leading_nothing_gets_an_empty_answer(self) -> None:
        self.member("Nora Nothing", "user-nothing")
        self.as_leader(sub="user-nothing")
        body = self.client.get("/insights/my-activity").json()
        self.assertEqual(([], []), (body["groups"], body["leaders"]))

    def test_weeks_must_be_4_8_12_or_26(self) -> None:
        self.as_leader()
        response = self.client.get("/insights/my-activity?weeks=5")
        self.assertEqual(422, response.status_code)
        self.assertIn("weeks", response.json()["detail"])
        self.assertEqual(8, self.client.get("/insights/my-activity").json()["weeks"])

    def test_an_elders_only_visit_is_not_reached_for_the_leader_but_is_for_the_elder(self) -> None:
        person = self.member("Pia Person")
        self.join(person)
        self.entry(
            self.elder,
            [person],
            visibility=CareLogVisibility.PRIVATE,
            occurred_on=TODAY - timedelta(days=6),
        )
        elder_group = self.client.get(f"/insights/leader-activity?groupId={self.grp.id}").json()["groups"][0]
        self.assertEqual({"reached": 1, "roster": 1}, elder_group["peopleReached"])
        self.as_leader()
        leader_group = self.client.get("/insights/my-activity").json()["groups"][0]
        self.assertEqual({"reached": 0, "roster": 1}, leader_group["peopleReached"])
