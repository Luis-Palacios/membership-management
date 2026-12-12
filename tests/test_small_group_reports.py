"""DB integration tests for small group reports: draft visibility, versions, observations, no-meetings."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.church_time import church_today
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.small_groups.models import (
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupRole,
    Weekday,
)
from membership_management.data.small_groups.services import build_report_detail

if TYPE_CHECKING:
    from membership_management.data.members.models import Member

LEADER_PERMS = {
    "smallGroups": ["view"],
    "smallGroupReports": ["view", "create", "update"],
}
ELDER_NO_OBS = {
    "smallGroups": ["view", "all"],
    "smallGroupReports": ["view", "create", "update", "delete"],
}
ELDER_OBS = {
    "smallGroups": ["view", "all"],
    "smallGroupReports": ["view", "viewObservations", "create", "update", "delete"],
}


class SmallGroupReportsRouteTests(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()
        fast_path = patch("membership_management.api.routers.small_group_reports.run_fast_path")
        fast_path.start()
        self.addCleanup(fast_path.stop)

        self.lena = self.member("Lena Leader", "user-lena")
        self.cole = self.member("Cole CoLeader", "user-cole")
        self.pia = self.member("Pia Participant", "user-pia")
        self.elder = self.member("Erin Elder", "user-elder")
        self.marco = self.member("Marco Other", "user-marco")

        self.g1 = self.group("Grupo Norte", [self.pia], leader=self.lena)
        self.g1.meeting_day = Weekday.WEDNESDAY
        self.db.add(
            SmallGroupMember.for_group(
                self.g1,
                member_id=self.cole.id,
                role=SmallGroupRole.CO_LEADER,
                joined_at=date(2026, 1, 1),
            )
        )
        self.g2 = self.group("Grupo Sur", [], leader=self.marco)
        self.g2.meeting_day = Weekday.THURSDAY
        self.g3 = self.group("Grupo Sin Dia", [], leader=self.marco)
        self.g3.meeting_day = None
        self.db.flush()

        self.claims = AuthClaims(sub="user-lena", church="petra-managua", perms=LEADER_PERMS)
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.db.expunge_all()

    def _as(self, member: Member, perms: dict[str, list[str]]) -> None:
        self.claims = AuthClaims(sub=member.user_id or "", church="petra-managua", perms=perms)

    def _held_body(
        self,
        *,
        meeting_date: date,
        status: str = "submitted",
        version: int | None = None,
        observation: str | None = None,
        nullable_answers: bool = False,
    ) -> dict[str, Any]:
        attendances = []
        for member in (self.lena, self.cole, self.pia):
            row: dict[str, Any] = {
                "memberId": member.id,
                "attendedGroup": None if nullable_answers else True,
                "attendedChurch": None if nullable_answers else True,
            }
            if member.id == self.pia.id and observation is not None:
                row["observation"] = observation
            attendances.append(row)
        body: dict[str, Any] = {
            "held": True,
            "meetingDate": meeting_date.isoformat(),
            "status": status,
            "sections": {"prayer": [], "praise": [], "followUp": []},
            "attendances": attendances,
        }
        if version is not None:
            body["version"] = version
        return body

    def test_draft_visibility_follows_leaders_and_starter(self) -> None:
        meeting_date = church_today() - timedelta(days=2)
        created = self.client.post(
            f"/small-groups/{self.g1.id}/reports",
            json=self._held_body(meeting_date=meeting_date, status="draft", nullable_answers=True),
        )
        self.assertEqual(201, created.status_code, created.text)
        draft_id = created.json()["id"]

        # Leader and co-leader both see the draft.
        self.assertEqual(200, self.client.get(f"/small-group-reports/{draft_id}").status_code)
        self._as(self.cole, LEADER_PERMS)
        self.assertEqual(200, self.client.get(f"/small-group-reports/{draft_id}").status_code)

        # Full-scope elder who does not lead g1 gets 404 on detail and doesn't see the draft in list.
        self._as(self.elder, ELDER_OBS)
        self.assertEqual(404, self.client.get(f"/small-group-reports/{draft_id}").status_code)
        listed = self.client.get(
            f"/small-group-reports?from={meeting_date.isoformat()}&to={meeting_date.isoformat()}&status=draft"
        )
        self.assertEqual(200, listed.status_code)
        self.assertEqual([], listed.json()["items"])

        # Remove Lena from leadership: starter still sees their own draft until submitted.
        self.db.expire_all()
        for row in self.db.query(SmallGroupMember).filter(
            SmallGroupMember.small_group_id == self.g1.id,
            SmallGroupMember.member_id == self.lena.id,
            SmallGroupMember.left_at.is_(None),
        ):
            row.left_at = church_today()
        self.db.flush()
        self._as(self.lena, LEADER_PERMS)
        self.assertEqual(200, self.client.get(f"/small-group-reports/{draft_id}").status_code)

    def test_optimistic_locking_and_observation_visibility(self) -> None:
        meeting_date = church_today() - timedelta(days=3)
        draft_resp = self.client.post(
            f"/small-groups/{self.g1.id}/reports",
            json=self._held_body(
                meeting_date=meeting_date,
                status="draft",
                observation="Needs follow-up",
            ),
        )
        self.assertEqual(201, draft_resp.status_code, draft_resp.text)
        draft = draft_resp.json()

        # PATCH without version fails validation (422).
        no_ver = self.client.patch(
            f"/small-group-reports/{draft['id']}",
            json=self._held_body(meeting_date=meeting_date, observation="Edited"),
        )
        self.assertEqual(422, no_ver.status_code)

        # PATCH with current version bumps version; stale version returns 409 report_version_conflict.
        saved_resp = self.client.patch(
            f"/small-group-reports/{draft['id']}",
            json=self._held_body(
                meeting_date=meeting_date,
                version=draft["version"],
                observation="Needs follow-up",
            ),
        )
        self.assertEqual(200, saved_resp.status_code, saved_resp.text)
        saved = saved_resp.json()
        self.assertEqual(draft["version"] + 1, saved["version"])

        stale_patch = self.client.patch(
            f"/small-group-reports/{draft['id']}",
            json=self._held_body(
                meeting_date=meeting_date,
                version=draft["version"],
                observation="Stale",
            ),
        )
        self.assertEqual(
            (409, "report_version_conflict"),
            (stale_patch.status_code, stale_patch.json()["code"]),
        )
        self.assertEqual(saved["version"], stale_patch.json()["version"])

        stale_submit = self.client.post(
            f"/small-group-reports/{draft['id']}/submit",
            json={"version": draft["version"]},
        )
        self.assertEqual(
            (409, "report_version_conflict"),
            (stale_submit.status_code, stale_submit.json()["code"]),
        )

        # Submit with current version.
        submitted = self.client.post(
            f"/small-group-reports/{draft['id']}/submit",
            json={"version": saved["version"]},
        )
        self.assertEqual(200, submitted.status_code, submitted.text)
        report_id = submitted.json()["id"]

        # Group leader and caller with viewObservations see observations.
        leader_view = self.client.get(f"/small-group-reports/{report_id}").json()
        self.assertEqual(1, leader_view["totals"]["observations"])
        pia_row = next(a for a in leader_view["attendances"] if a["person"]["id"] == self.pia.id)
        self.assertEqual("Needs follow-up", pia_row["observation"])

        self._as(self.elder, ELDER_OBS)
        obs_view = self.client.get(f"/small-group-reports/{report_id}").json()
        self.assertEqual(1, obs_view["totals"]["observations"])

        # Week overview gates on smallGroupReports: viewObservations.
        self._as(self.elder, ELDER_NO_OBS)
        self.assertEqual(403, self.client.get("/small-group-reports/week").status_code)
        self._as(self.elder, ELDER_OBS)
        self.assertEqual(200, self.client.get("/small-group-reports/week").status_code)

        # Service hiding rule: observations_visible is False without sees_all_observations or leads_group.
        self.db.expire_all()
        report_row = self.db.get_one(SmallGroupReport, report_id)
        hidden_detail = build_report_detail(
            self.db,
            report_row,
            sees_all_observations=False,
            leads_group=False,
        )
        self.assertFalse(hidden_detail.observations_visible)

    def test_no_meeting_report_and_church_wide_no_meeting_week_lifecycle(self) -> None:
        # Single-group not-held report cannot change to held=True on edit.
        single_date = church_today() - timedelta(days=21)
        not_held = self.client.post(
            f"/small-groups/{self.g1.id}/reports",
            json={"held": False, "meetingDate": single_date.isoformat(), "notHeldReason": "Holiday"},
        )
        self.assertEqual(201, not_held.status_code, not_held.text)
        not_held_json = not_held.json()
        kind_change = self.client.patch(
            f"/small-group-reports/{not_held_json['id']}",
            json=self._held_body(meeting_date=single_date, version=not_held_json["version"]),
        )
        self.assertEqual(422, kind_change.status_code)

        # Pick a past week where g1 already has a held report so it gets skipped as reported.
        week_day = church_today() - timedelta(days=10)
        # Ensure g1's meeting date falls inside the same Sunday..Saturday church week as week_day.
        days_since_sunday = (week_day.weekday() + 1) % 7
        week_start = week_day - timedelta(days=days_since_sunday)
        g1_day = week_start + timedelta(days=Weekday.WEDNESDAY % 7)
        self.assertEqual(
            201,
            self.client.post(
                f"/small-groups/{self.g1.id}/reports",
                json=self._held_body(meeting_date=g1_day),
            ).status_code,
        )

        # Now test church-wide no-meeting week on an empty earlier week: marks g1 & g2, skips g3 (no day).
        # Wait: let's mark week_day's week first so g1 is skipped as reported, g2 is marked, g3 noMeetingDay.
        self._as(self.elder, ELDER_OBS)
        marked = self.client.post(
            "/no-meeting-weeks",
            json={"date": week_day.isoformat(), "reason": "Church retreat"},
        )
        self.assertEqual(201, marked.status_code, marked.text)
        week = marked.json()
        self.assertEqual(1, week["marked"])
        self.assertEqual({"reported": 1, "noMeetingDay": 1}, week["skipped"])

        # Re-running returns 200 with marked=0.
        rerun = self.client.post(
            "/no-meeting-weeks",
            json={"date": week_day.isoformat(), "reason": "Ignored"},
        )
        self.assertEqual(200, rerun.status_code)
        self.assertEqual(0, rerun.json()["marked"])

        # Find g2's generated report and g1's untouched report; let's also mark a second week where both
        # g1 and g2 get linked so we can verify unlinking one leaves the other linked.
        other_week_day = church_today() - timedelta(days=35)
        both = self.client.post(
            "/no-meeting-weeks",
            json={"date": other_week_day.isoformat(), "reason": "Storm"},
        )
        self.assertEqual(201, both.status_code, both.text)
        other_week_id = both.json()["id"]

        self.db.expire_all()
        linked_reports = list(
            self.db.query(SmallGroupReport).filter(SmallGroupReport.no_meeting_week_id == other_week_id).all()
        )
        self.assertEqual(2, len(linked_reports))
        g1_report = next(r for r in linked_reports if r.small_group_id == self.g1.id)
        g2_report = next(r for r in linked_reports if r.small_group_id == self.g2.id)

        # Lena edits g1's report reason -> unlinks it from the church-wide week.
        self._as(self.lena, LEADER_PERMS)
        edited = self.client.patch(
            f"/small-group-reports/{g1_report.id}",
            json={
                "held": False,
                "meetingDate": g1_report.meeting_date.isoformat(),
                "notHeldReason": "Leader sick",
                "version": g1_report.version,
            },
        )
        self.assertEqual(200, edited.status_code, edited.text)
        self.assertIsNone(edited.json()["noMeetingWeekId"])

        # Updating week reason updates g2's still-linked report, not g1's unlinked one.
        self._as(self.elder, ELDER_OBS)
        updated_week = self.client.patch(
            f"/no-meeting-weeks/{other_week_id}",
            json={"reason": "Power outage"},
        )
        self.assertEqual(200, updated_week.status_code)
        self.assertEqual(1, updated_week.json()["linkedCount"])

        self.db.expire_all()
        self.assertEqual("Leader sick", self.db.get_one(SmallGroupReport, g1_report.id).not_held_reason)
        self.assertEqual("Power outage", self.db.get_one(SmallGroupReport, g2_report.id).not_held_reason)

        # Deleting the week deletes g2's linked report and leaves g1's edited report intact.
        self.assertEqual(204, self.client.delete(f"/no-meeting-weeks/{other_week_id}").status_code)
        self.db.expire_all()
        self.assertIsNotNone(self.db.get(SmallGroupReport, g1_report.id))
        self.assertIsNone(self.db.get(SmallGroupReport, g2_report.id))
