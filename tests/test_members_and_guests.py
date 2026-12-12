"""DB integration tests for members, /me/member, and guests (scopes, feature flags, deactivation)."""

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
from membership_management.data.guests.models import GuestInactiveReason, GuestStatus
from membership_management.data.members.models import MemberInactiveReason, MemberStatus
from membership_management.data.small_groups.models import (
    LeftReason,
    SmallGroupMember,
    SmallGroupRole,
)
from membership_management.data.tenancy import use_church

if TYPE_CHECKING:
    from membership_management.data.members.models import Member


class MembersAndGuestsRouteTests(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()
        self.lena = self.member("Lena Leader", "user-lena")
        self.pia = self.member("Pia Active", "user-pia")
        self.unlinked = self.member("Unlinked Member", None)
        self.former = self.member("Former Member", "user-former")
        self.marco = self.member("Marco Other", "user-marco")
        self.closed_member = self.member("Closed Group Member", "user-closed")

        self.g1 = self.group("Grupo Norte", [self.pia, self.unlinked], left=[self.former], leader=self.lena)
        self.g2 = self.group("Grupo Sur", [], leader=self.marco)
        self.g_closed = self.group("Grupo Cerrado", [self.closed_member], leader=self.lena)
        self.g_closed.closed_at = date(2026, 6, 15)
        for row in self.db.scalars(
            select(SmallGroupMember).where(
                SmallGroupMember.small_group_id == self.g_closed.id,
                SmallGroupMember.left_at.is_(None),
            )
        ):
            row.left_at = date(2026, 6, 15)
        self.db.flush()

        self.claims = AuthClaims(sub="user-lena", church="petra-managua", perms={})
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.db.expunge_all()

    def _as(
        self,
        member: Member | None,
        perms: dict[str, list[str]],
        *,
        church: str = "petra-managua",
        sub: str | None = None,
    ) -> None:
        user_id = sub if sub is not None else (member.user_id if member is not None else "user-anon")
        self.claims = AuthClaims(sub=user_id or "", church=church, perms=perms)

    def test_member_scope_and_own_profile_rules(self) -> None:
        # Scoped leader sees active members in open led groups only.
        self._as(self.lena, {"members": ["view"], "smallGroups": ["view"]})
        self.assertEqual(200, self.client.get(f"/members/{self.pia.id}").status_code)
        self.assertEqual(404, self.client.get(f"/members/{self.marco.id}").status_code)
        self.assertEqual(404, self.client.get(f"/members/{self.former.id}").status_code)
        self.assertEqual(404, self.client.get(f"/members/{self.closed_member.id}").status_code)

        # Caller with no permissions still reads their own member; PATCH /me/member gates on ownProfile.
        self._as(self.pia, {})
        self.assertEqual(200, self.client.get(f"/members/{self.pia.id}").status_code)
        self.assertEqual(403, self.client.get(f"/members/{self.lena.id}").status_code)
        self.assertEqual(
            403,
            self.client.patch("/me/member", json={"phone": "8888-0000"}).status_code,
        )

        self._as(self.pia, {"ownProfile": ["update"]})
        updated = self.client.patch("/me/member", json={"name": "Pia Updated", "phone": "8888-0000"})
        self.assertEqual(200, updated.status_code, updated.text)
        self.assertEqual("Pia Updated", updated.json()["name"])
        self.assertEqual("8888-0000", updated.json()["phone"])
        # Email cannot be updated through /me/member.
        self.assertEqual(
            422,
            self.client.patch("/me/member", json={"email": "new@example.org"}).status_code,
        )

    def test_linked_member_email_guard_and_deactivation_invariants(self) -> None:
        # Scoped leader can change email of an unlinked member, not a user-linked member.
        self._as(self.lena, {"members": ["view", "update"], "smallGroups": ["view"]})
        ok = self.client.patch(f"/members/{self.unlinked.id}", json={"email": "unlinked@example.org"})
        self.assertEqual(200, ok.status_code, ok.text)
        self.assertEqual("unlinked@example.org", ok.json()["email"])

        blocked = self.client.patch(f"/members/{self.pia.id}", json={"email": "pia@example.org"})
        self.assertEqual(403, blocked.status_code)

        # Caller with members: all can change a user-linked member's email.
        self._as(self.lena, {"members": ["view", "update", "all", "setStatus"], "smallGroups": ["view"]})
        allowed = self.client.patch(f"/members/{self.pia.id}", json={"email": "pia@example.org"})
        self.assertEqual(200, allowed.status_code, allowed.text)

        effective = (church_today() - timedelta(days=1)).isoformat()
        deactivate_body = {
            "reason": MemberInactiveReason.MOVED_AWAY.value,
            "effectiveDate": effective,
            "note": "Moved to Leon",
        }
        # Cannot deactivate self.
        self_resp = self.client.post(f"/members/{self.lena.id}/deactivate", json=deactivate_body)
        self.assertEqual((409, "self"), (self_resp.status_code, self_resp.json()["code"]))

        # Cannot deactivate an active group leader.
        self._as(self.marco, {"members": ["view", "all", "setStatus"]})
        leader_resp = self.client.post(f"/members/{self.lena.id}/deactivate", json=deactivate_body)
        self.assertEqual((409, "leads_group"), (leader_resp.status_code, leader_resp.json()["code"]))
        self.assertEqual([self.g1.id], [g["id"] for g in leader_resp.json()["groups"]])

        # Deactivating a regular member ends open groups and hides private reason without setStatus.
        deactivated = self.client.post(f"/members/{self.pia.id}/deactivate", json=deactivate_body)
        self.assertEqual(200, deactivated.status_code, deactivated.text)
        self.assertEqual(MemberStatus.INACTIVE.value, deactivated.json()["status"])
        self.assertEqual([], deactivated.json()["smallGroups"])
        self.assertEqual(MemberInactiveReason.MOVED_AWAY.value, deactivated.json()["inactiveReason"])

        self._as(self.marco, {"members": ["view", "all"]})
        public_detail = self.client.get(f"/members/{self.pia.id}")
        self.assertEqual(200, public_detail.status_code)
        self.assertEqual(MemberStatus.INACTIVE.value, public_detail.json()["status"])
        self.assertIsNone(public_detail.json()["inactiveReason"])
        self.assertIsNone(public_detail.json()["inactiveNote"])

    def test_guest_feature_flag_when_off_blocks_creation_only(self) -> None:
        sur = self.other_church("petra-sur")  # guest_groups_enabled defaults to False
        with use_church(sur):
            sur_admin = self.member("Sur Admin", "user-sur-admin")
            existing_guest = self.guest("Existing Guest")
        self.db.expunge_all()

        self._as(
            sur_admin,
            {
                "smallGroups": ["view", "all", "create"],
                "guests": ["view", "all", "create"],
            },
            church="petra-sur",
        )
        self.assertEqual(
            409,
            self.client.post("/small-groups", json={"name": "Guest Group", "audience": "guests"}).status_code,
        )
        self.assertEqual(409, self.client.post("/guests", json={"name": "New Guest"}).status_code)
        self.assertEqual(200, self.client.get(f"/guests/{existing_guest.id}").status_code)

    def test_guest_group_rules_scope_deactivation_and_reactivation(self) -> None:
        g_guest_1 = self.guest_group("Visitantes 1", [])
        g_guest_2 = self.guest_group("Visitantes 2", [])
        self.db.add(
            SmallGroupMember.for_group(
                g_guest_1, member_id=self.lena.id, role=SmallGroupRole.LEADER, joined_at=date(2026, 1, 1)
            )
        )
        self.db.add(
            SmallGroupMember.for_group(
                g_guest_2, member_id=self.marco.id, role=SmallGroupRole.LEADER, joined_at=date(2026, 1, 1)
            )
        )
        g_other_guest = self.guest("Other Guest")
        self.db.add(
            SmallGroupMember.for_group(g_guest_2, guest_id=g_other_guest.id, joined_at=date(2026, 1, 1))
        )
        self.db.flush()

        self._as(
            self.lena,
            {
                "smallGroups": ["view", "all", "manageMembers"],
                "guests": ["view", "create", "deactivate"],
            },
        )
        # Member group rejects adding a guest with 422.
        not_guest_group = self.client.post(
            f"/small-groups/{self.g1.id}/guests",
            json={"newGuest": {"name": "Carlos Visitante"}},
        )
        self.assertEqual(422, not_guest_group.status_code)

        # Create a guest straight into guest group 1.
        added = self.client.post(
            f"/small-groups/{g_guest_1.id}/guests",
            json={"newGuest": {"name": "Carlos Visitante"}},
        )
        self.assertEqual(201, added.status_code, added.text)
        carlos_id = added.json()["guestId"]

        # GuestScope: Lena sees Carlos in her guest group, not Other Guest in group 2.
        self._as(self.lena, {"smallGroups": ["view", "manageMembers"], "guests": ["view", "deactivate"]})
        self.assertEqual(200, self.client.get(f"/guests/{carlos_id}").status_code)
        self.assertEqual(404, self.client.get(f"/guests/{g_other_guest.id}").status_code)

        # Leader of only a member group gets 404 on guests.
        self._as(self.pia, {"smallGroups": ["view"], "guests": ["view"]})
        self.assertEqual(404, self.client.get(f"/guests/{carlos_id}").status_code)

        # Moving an active guest to another guest group requires moveFromOtherGroup=true.
        self._as(
            self.lena,
            {"smallGroups": ["view", "all", "manageMembers"], "guests": ["view", "deactivate"]},
        )
        conflict = self.client.post(f"/small-groups/{g_guest_2.id}/guests", json={"guestId": carlos_id})
        self.assertEqual(409, conflict.status_code)
        self.assertEqual(g_guest_1.id, conflict.json()["otherGroup"]["id"])

        moved = self.client.post(
            f"/small-groups/{g_guest_2.id}/guests",
            json={"guestId": carlos_id, "moveFromOtherGroup": True},
        )
        self.assertEqual(201, moved.status_code, moved.text)

        # After the move, Lena no longer sees Carlos in GuestScope; Marco (leader of g_guest_2) deactivates.
        self.assertEqual(404, self.client.get(f"/guests/{carlos_id}").status_code)
        self._as(self.marco, {"smallGroups": ["view"], "guests": ["view", "deactivate"]})
        deactivated = self.client.post(
            f"/guests/{carlos_id}/deactivate",
            json={
                "reason": GuestInactiveReason.STOPPED_ATTENDING.value,
                "effectiveDate": church_today().isoformat(),
            },
        )
        self.assertEqual(200, deactivated.status_code, deactivated.text)
        self.assertEqual(GuestStatus.INACTIVE.value, deactivated.json()["status"])
        self.assertIsNone(deactivated.json()["currentGroup"])
        self.assertEqual(LeftReason.GUEST_INACTIVE.value, deactivated.json()["groupHistory"][0]["leftReason"])

        # Re-adding an inactive guest returns 409 guest_inactive unless reactivate=true.
        self._as(self.lena, {"smallGroups": ["view", "all", "manageMembers"], "guests": ["view"]})
        inactive_err = self.client.post(f"/small-groups/{g_guest_1.id}/guests", json={"guestId": carlos_id})
        self.assertEqual((409, "guest_inactive"), (inactive_err.status_code, inactive_err.json()["code"]))

        # reactivate=true requires guests: reactivate.
        forbidden = self.client.post(
            f"/small-groups/{g_guest_1.id}/guests",
            json={"guestId": carlos_id, "reactivate": True},
        )
        self.assertEqual(403, forbidden.status_code)

        self._as(
            self.lena,
            {
                "smallGroups": ["view", "all", "manageMembers"],
                "guests": ["view", "reactivate"],
            },
        )
        reactivated = self.client.post(
            f"/small-groups/{g_guest_1.id}/guests",
            json={"guestId": carlos_id, "reactivate": True, "reactivateNote": "Returned"},
        )
        self.assertEqual(201, reactivated.status_code, reactivated.text)
        detail = self.client.get(f"/guests/{carlos_id}").json()
        self.assertEqual(GuestStatus.ACTIVE.value, detail["status"])
        self.assertEqual(g_guest_1.id, detail["currentGroup"]["id"])
