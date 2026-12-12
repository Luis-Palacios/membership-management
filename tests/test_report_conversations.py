"""DB integration tests for report conversations: audience gating, unread/read-all, resolve/reopen."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import quote

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.church_time import church_today
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.small_groups.models import (
    ReportSection,
    ReportStatus,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupReportItem,
)

if TYPE_CHECKING:
    from membership_management.data.members.models import Member

LEADER_PERMS = {"smallGroups": ["view"], "smallGroupReports": ["view"]}
ELDER_NO_OBS = {"smallGroups": ["view", "all"], "smallGroupReports": ["view"]}
ELDER_OBS = {"smallGroups": ["view", "all"], "smallGroupReports": ["view", "viewObservations"]}


class ReportConversationsRouteTests(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()
        fast_path = patch("membership_management.api.routers.report_conversations.run_fast_path")
        fast_path.start()
        self.addCleanup(fast_path.stop)

        self.lena = self.member("Lena Leader", "user-lena")
        self.pia = self.member("Pia Participant", "user-pia")
        self.marco = self.member("Marco Leader", "user-marco")
        self.nina = self.member("Nina Participant", "user-nina")
        self.elder = self.member("Erin Elder", "user-elder")

        self.g1 = self.group("Grupo Norte", [self.pia], leader=self.lena)
        self.g2 = self.group("Grupo Sur", [self.nina], leader=self.marco)

        meeting_date = church_today() - timedelta(days=3)
        self.r1 = SmallGroupReport(
            small_group_id=self.g1.id,
            meeting_date=meeting_date,
            held=True,
            status=ReportStatus.SUBMITTED,
            started_by_member_id=self.lena.id,
            submitted_by_member_id=self.lena.id,
            submitted_at=datetime.now(UTC),
            attendances=[
                SmallGroupReportAttendance(member_id=self.lena.id, attended_group=True, attended_church=True),
                SmallGroupReportAttendance(
                    member_id=self.pia.id,
                    attended_group=False,
                    attended_church=True,
                    observation="Needs visit",
                ),
            ],
            items=[
                SmallGroupReportItem(
                    section=ReportSection.PRAYER,
                    position=0,
                    text="Pray for Pia",
                )
            ],
        )
        self.r2 = SmallGroupReport(
            small_group_id=self.g2.id,
            meeting_date=meeting_date,
            held=True,
            status=ReportStatus.SUBMITTED,
            started_by_member_id=self.marco.id,
            submitted_by_member_id=self.marco.id,
            submitted_at=datetime.now(UTC),
            attendances=[
                SmallGroupReportAttendance(
                    member_id=self.marco.id, attended_group=True, attended_church=True
                ),
                SmallGroupReportAttendance(
                    member_id=self.nina.id,
                    attended_group=True,
                    attended_church=True,
                    observation="Doing well",
                ),
            ],
        )
        self.db.add_all([self.r1, self.r2])
        self.db.flush()

        self.claims = AuthClaims(sub="user-lena", church="petra-managua", perms=LEADER_PERMS)
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.db.expunge_all()

    def _as(self, member: Member | None, perms: dict[str, list[str]], *, sub: str | None = None) -> None:
        user_id = sub if sub is not None else (member.user_id if member is not None else "user-unlinked")
        self.claims = AuthClaims(sub=user_id or "", church="petra-managua", perms=perms)

    def test_audience_gating_sides_and_linked_member_requirement(self) -> None:
        # Lena comments on g1's attendance row and prayer section (side=leaders).
        att_thread = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
            json={"body": "Checking in on Pia"},
        )
        self.assertEqual(201, att_thread.status_code, att_thread.text)
        self.assertEqual("leaders", att_thread.json()["comments"][0]["author"]["side"])

        sec_thread = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/sections/prayer/comments",
            json={"body": "Let us pray together"},
        )
        self.assertEqual(201, sec_thread.status_code, sec_thread.text)

        # Lena gets 404 on g2 outside her scope.
        self.assertEqual(
            404,
            self.client.get(f"/small-group-reports/{self.r2.id}/conversations/{self.nina.id}").status_code,
        )
        self.assertEqual(
            404,
            self.client.post(
                f"/small-group-reports/{self.r2.id}/conversations/{self.nina.id}/comments",
                json={"body": "Out of scope"},
            ).status_code,
        )

        # Full-scope caller without viewObservations gets 403 on reading and commenting.
        self._as(self.elder, ELDER_NO_OBS)
        self.assertEqual(
            403,
            self.client.get(f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}").status_code,
        )
        self.assertEqual(
            403,
            self.client.post(
                f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
                json={"body": "No obs perm"},
            ).status_code,
        )

        # Unlinked user even with viewObservations gets 409 when posting a comment.
        self._as(None, ELDER_OBS, sub="user-unlinked")
        self.assertEqual(
            409,
            self.client.post(
                f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
                json={"body": "No linked member"},
            ).status_code,
        )

        # Elder with viewObservations reads and replies on side=elders.
        self._as(self.elder, ELDER_OBS)
        reply = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
            json={"body": "Thank you for the update"},
        )
        self.assertEqual(201, reply.status_code, reply.text)
        self.assertEqual("elders", reply.json()["comments"][-1]["author"]["side"])

    def test_unread_badge_read_all_and_delete_preserves_activity(self) -> None:
        # Lena posts a comment, then deletes it (leaving activity intact for read-all).
        created = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
            json={"body": "Initial note"},
        )
        self.assertEqual(201, created.status_code, created.text)
        comment_id = created.json()["comments"][0]["id"]

        # Elder sees needsMyReply=1 and hasUnread=True; thread is in unread and reply tabs.
        self._as(self.elder, ELDER_OBS)
        counts = self.client.get("/report-conversations/counts").json()
        self.assertEqual({"needsMyReply": 1, "hasUnread": True}, counts)

        unread_inbox = self.client.get("/report-conversations?tab=unread").json()
        self.assertEqual(1, unread_inbox["total"])
        self.assertEqual(1, unread_inbox["counts"]["unread"])
        self.assertEqual(1, self.client.get("/report-conversations?tab=reply").json()["total"])

        # Delete the comment before elder marks read: read-all still marks up to last_activity_at.
        self._as(self.lena, LEADER_PERMS)
        self.assertEqual(
            200,
            self.client.delete(f"/report-conversation-comments/{comment_id}").status_code,
        )

        self._as(self.elder, ELDER_OBS)
        marked = self.client.post("/report-conversations/read-all")
        self.assertEqual(200, marked.status_code)
        self.assertEqual(1, marked.json()["marked"])

        after_counts = self.client.get("/report-conversations/counts").json()
        self.assertEqual({"needsMyReply": 1, "hasUnread": False}, after_counts)
        self.assertEqual(0, self.client.get("/report-conversations?tab=unread").json()["total"])

    def test_resolve_stale_reopen_and_resolved_since_filter(self) -> None:
        thread = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
            json={"body": "First"},
        ).json()
        conv_id = thread["id"]
        first_comment_id = thread["comments"][0]["id"]

        # Elder adds a second comment so first_comment_id is now stale.
        self._as(self.elder, ELDER_OBS)
        second = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
            json={"body": "Second"},
        ).json()
        second_comment_id = second["comments"][-1]["id"]

        # Resolving with stale lastCommentId returns 409 with current thread.
        stale = self.client.post(
            f"/report-conversations/{conv_id}/resolve",
            json={"lastCommentId": first_comment_id},
        )
        self.assertEqual(409, stale.status_code)
        self.assertEqual(2, len(stale.json()["conversation"]["comments"]))

        # Resolving with latest lastCommentId succeeds.
        resolved = self.client.post(
            f"/report-conversations/{conv_id}/resolve",
            json={"lastCommentId": second_comment_id},
        )
        self.assertEqual(200, resolved.status_code, resolved.text)
        self.assertEqual("resolved", resolved.json()["status"])

        # resolvedSince is rejected on non-resolved tabs.
        past_iso = quote((datetime.now(UTC) - timedelta(hours=1)).isoformat())
        future_iso = quote((datetime.now(UTC) + timedelta(hours=1)).isoformat())
        self.assertEqual(
            422,
            self.client.get(f"/report-conversations?tab=open&resolvedSince={past_iso}").status_code,
        )

        # resolvedSince filters resolved threads properly.
        self.assertEqual(
            1,
            self.client.get(f"/report-conversations?tab=resolved&resolvedSince={past_iso}").json()["total"],
        )
        self.assertEqual(
            0,
            self.client.get(f"/report-conversations?tab=resolved&resolvedSince={future_iso}").json()["total"],
        )

        # Posting a new comment reopens a resolved thread.
        reopened = self.client.post(
            f"/small-group-reports/{self.r1.id}/conversations/{self.pia.id}/comments",
            json={"body": "Follow-up"},
        )
        self.assertEqual(201, reopened.status_code)
        self.assertEqual("open", reopened.json()["status"])
