"""DB integration tests for small group routes: scoping, leader transfers, guards, and closing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from sqlalchemy import select

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.church_time import church_today
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.small_groups.models import (
    ReportStatus,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupRole,
)

if TYPE_CHECKING:
    from membership_management.data.members.models import Member

FULL_PERMS = {
    "smallGroups": [
        "view",
        "all",
        "create",
        "update",
        "close",
        "manageMembers",
        "setLeader",
    ]
}
LEADER_PERMS = {"smallGroups": ["view", "manageMembers"]}


class SmallGroupsRouteTests(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()
        self.lena = self.member("Lena Leader", "user-lena")
        self.pia = self.member("Pia Participant", "user-pia")
        self.marco = self.member("Marco Other", "user-marco")
        self.nina = self.member("Nina Newcomer", "user-nina")

        self.g1 = self.group("Grupo Norte", [self.pia], leader=self.lena)
        self.g2 = self.group("Grupo Sur", [], leader=self.marco)

        self.claims = AuthClaims(sub="user-lena", church="petra-managua", perms=LEADER_PERMS)
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.db.expunge_all()

    def _as(self, member: Member, perms: dict[str, list[str]]) -> None:
        self.claims = AuthClaims(sub=member.user_id or "", church="petra-managua", perms=perms)

    def test_scope_filters_list_and_detail(self) -> None:
        listed = self.client.get("/small-groups")
        self.assertEqual(200, listed.status_code)
        self.assertEqual([self.g1.id], [g["id"] for g in listed.json()])

        self.assertEqual(200, self.client.get(f"/small-groups/{self.g1.id}").status_code)
        self.assertEqual(404, self.client.get(f"/small-groups/{self.g2.id}").status_code)

        self._as(self.lena, FULL_PERMS)
        all_groups = self.client.get("/small-groups")
        self.assertEqual(200, all_groups.status_code)
        self.assertEqual({self.g1.id, self.g2.id}, {g["id"] for g in all_groups.json()})

        self._as(self.pia, {})
        self.assertEqual(403, self.client.get("/small-groups").status_code)

    def test_put_leader_atomically_demotes_current_leader_and_keeps_history(self) -> None:
        self._as(self.lena, FULL_PERMS)

        # Promote existing member Pia -> Lena becomes co_leader, Pia becomes leader.
        promote_existing = self.client.put(
            f"/small-groups/{self.g1.id}/leader", json={"memberId": self.pia.id}
        )
        self.assertEqual(200, promote_existing.status_code, promote_existing.text)
        roles = {row["person"]["id"]: row["role"] for row in promote_existing.json()["members"]}
        self.assertEqual({self.pia.id: "leader", self.lena.id: "co_leader"}, roles)

        summary = next(g for g in self.client.get("/small-groups").json() if g["id"] == self.g1.id)
        self.assertEqual((self.pia.id, "Pia Participant"), (summary["leaderMemberId"], summary["leaderName"]))

        # Promote member not yet in the group (Nina) -> Pia becomes co_leader, Nina joins as leader.
        promote_new = self.client.put(f"/small-groups/{self.g1.id}/leader", json={"memberId": self.nina.id})
        self.assertEqual(200, promote_new.status_code, promote_new.text)
        roles_after = {row["person"]["id"]: row["role"] for row in promote_new.json()["members"]}
        self.assertEqual(
            {self.nina.id: "leader", self.pia.id: "co_leader", self.lena.id: "co_leader"},
            roles_after,
        )

        self.db.expire_all()
        periods = list(
            self.db.scalars(select(SmallGroupMember).where(SmallGroupMember.small_group_id == self.g1.id))
        )
        active_leaders = [p for p in periods if p.left_at is None and p.role == SmallGroupRole.LEADER]
        closed_periods = [p for p in periods if p.left_at is not None]
        self.assertEqual([self.nina.id], [p.member_id for p in active_leaders])
        self.assertGreaterEqual(len(closed_periods), 2)

    def test_self_edit_and_leadership_role_guards(self) -> None:
        # Scoped leader cannot edit or remove their own membership row.
        self.assertEqual(
            403,
            self.client.patch(
                f"/small-groups/{self.g1.id}/members/{self.lena.id}",
                json={"role": "co_leader"},
            ).status_code,
        )
        self.assertEqual(
            403,
            self.client.delete(f"/small-groups/{self.g1.id}/members/{self.lena.id}").status_code,
        )

        # Without smallGroups: setLeader, cannot add as leader or change/remove an active leader.
        self._as(
            self.marco,
            {"smallGroups": ["view", "all", "manageMembers"]},
        )
        self.assertEqual(
            403,
            self.client.post(
                f"/small-groups/{self.g1.id}/members",
                json={"memberId": self.nina.id, "role": "leader"},
            ).status_code,
        )
        self.assertEqual(
            403,
            self.client.patch(
                f"/small-groups/{self.g1.id}/members/{self.lena.id}",
                json={"role": "member"},
            ).status_code,
        )
        self.assertEqual(
            403,
            self.client.delete(f"/small-groups/{self.g1.id}/members/{self.lena.id}").status_code,
        )

    def test_close_group_discards_drafts_and_blocks_edits_while_keeping_leader_read_scope(self) -> None:
        meeting_date = min(church_today() - timedelta(days=1), date(2026, 12, 10))
        if meeting_date < date(2026, 1, 1):
            meeting_date = church_today()
        draft = SmallGroupReport(
            small_group_id=self.g1.id,
            meeting_date=meeting_date,
            held=True,
            status=ReportStatus.DRAFT,
            started_by_member_id=self.lena.id,
        )
        self.db.add(draft)
        self.db.flush()

        self._as(self.lena, FULL_PERMS)
        # Updating audience is always 422 even when it matches the current value.
        bad_audience = self.client.patch(f"/small-groups/{self.g1.id}", json={"audience": "members"})
        self.assertEqual(422, bad_audience.status_code)

        closed = self.client.post(f"/small-groups/{self.g1.id}/close")
        self.assertEqual(200, closed.status_code, closed.text)
        body = closed.json()
        self.assertIsNotNone(body["closedAt"])
        self.assertEqual(1, body["discardedDrafts"])
        self.assertEqual(0, body["memberCount"])

        # Re-closing, patching, adding members, and transferring leader all return 409.
        self.assertEqual(409, self.client.post(f"/small-groups/{self.g1.id}/close").status_code)
        self.assertEqual(
            409,
            self.client.patch(f"/small-groups/{self.g1.id}", json={"name": "Renamed"}).status_code,
        )
        self.assertEqual(
            409,
            self.client.post(
                f"/small-groups/{self.g1.id}/members",
                json={"memberId": self.nina.id},
            ).status_code,
        )
        self.assertEqual(
            409,
            self.client.put(
                f"/small-groups/{self.g1.id}/leader",
                json={"memberId": self.nina.id},
            ).status_code,
        )

        # Former leader retains read access to the closed group.
        self._as(self.lena, LEADER_PERMS)
        self.assertEqual(200, self.client.get(f"/small-groups/{self.g1.id}").status_code)

        self.db.expire_all()
        stored_group = self.db.get_one(SmallGroup, self.g1.id)
        self.assertIsNotNone(stored_group.closed_at)
        self.assertIsNone(self.db.get(SmallGroupReport, draft.id))
