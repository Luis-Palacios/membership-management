"""Group member order (group-member-order spec): unit and DB integration tests."""

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, cast

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from sqlalchemy import select

from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.guests.models import GuestInactiveReason
from membership_management.data.guests.services import deactivate_guest
from membership_management.data.members.models import Member, MemberInactiveReason
from membership_management.data.members.services import deactivate_member
from membership_management.data.small_groups.models import (
    GroupAudience,
    ReportStatus,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupRole,
    SmallGroupRosterPosition,
)
from membership_management.data.small_groups.results import DraftViewer, PersonKey, RosterPerson
from membership_management.data.small_groups.roster_positions import (
    delete_roster_position,
    get_roster_positions,
    roster_sort_key,
)
from membership_management.data.small_groups.services import (
    _roster_order,
    add_guest_to_group,
    add_small_group_member,
    build_report_detail,
    change_small_group_member_role,
    close_small_group,
    get_report_roster,
    remove_guest_from_group,
    remove_small_group_member,
    set_small_group_leader,
    set_small_group_roster_order,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

LEADER_PERMS = {
    "smallGroups": ["view", "update"],
    "smallGroupReports": ["view", "create", "submit"],
}
READ_ONLY_PERMS = {"smallGroups": ["view"]}
ALL_PERMS = {"smallGroups": ["view", "update", "all"]}


def _claims(member: Member, perms: dict[str, list[str]]) -> AuthClaims:
    return AuthClaims(sub=member.user_id or f"user-{member.id}", role="user", perms=perms)


class TestGroupMemberOrderUnit(unittest.TestCase):
    """Pure unit tests that run without a database."""

    def test_default_order_without_positions(self) -> None:
        people = [
            RosterPerson(None, 4, "Zoe Guest", SmallGroupRole.MEMBER, date(2026, 1, 1), 0),
            RosterPerson(2, None, "Carlos Member", SmallGroupRole.MEMBER, date(2026, 1, 1), 0),
            RosterPerson(3, None, "Ana CoLeader", SmallGroupRole.CO_LEADER, date(2026, 1, 1), 0),
            RosterPerson(1, None, "Luis Leader", SmallGroupRole.LEADER, date(2026, 1, 1), 0),
        ]
        ordered = sorted(people, key=lambda p: _roster_order(p, {}))
        self.assertEqual(
            [p.name for p in ordered], ["Luis Leader", "Ana CoLeader", "Carlos Member", "Zoe Guest"]
        )

    def test_custom_positions_interleave_roles_and_guests_and_put_unpositioned_last(self) -> None:
        people = [
            RosterPerson(1, None, "Luis Leader", SmallGroupRole.LEADER, date(2026, 1, 1), 0),
            RosterPerson(2, None, "Carlos Member", SmallGroupRole.MEMBER, date(2026, 1, 1), 0),
            RosterPerson(3, None, "Ana CoLeader", SmallGroupRole.CO_LEADER, date(2026, 1, 1), 0),
            RosterPerson(None, 4, "Zoe Guest", SmallGroupRole.MEMBER, date(2026, 1, 1), 0),
            RosterPerson(5, None, "New Member", SmallGroupRole.MEMBER, date(2026, 1, 2), 0),
            RosterPerson(None, 6, "New Guest", SmallGroupRole.MEMBER, date(2026, 1, 2), 0),
        ]
        positions: dict[PersonKey, int] = {
            ("guest", 4): 0,
            ("member", 2): 1,
            ("member", 1): 2,
        }
        ordered = sorted(people, key=lambda p: _roster_order(p, positions))
        self.assertEqual(
            [p.name for p in ordered],
            ["Zoe Guest", "Carlos Member", "Luis Leader", "Ana CoLeader", "New Member", "New Guest"],
        )

    def test_roster_sort_key_tiebreaks_deterministically(self) -> None:
        k1 = roster_sort_key({}, key=("member", 1), role=SmallGroupRole.MEMBER, name="Amy")
        k2 = roster_sort_key({}, key=("guest", 1), role=SmallGroupRole.MEMBER, name="Amy")
        self.assertLess(k1, k2)

    def test_delete_roster_position_requires_exactly_one_person_id(self) -> None:
        fake_session = cast("Session", None)
        with self.assertRaises(ValueError):
            delete_roster_position(fake_session, 1)
        with self.assertRaises(ValueError):
            delete_roster_position(fake_session, 1, member_id=1, guest_id=2)


class TestGroupMemberOrderDb(CareDbTestCase):
    """DB-backed tests for ordering, leaving paths, role changes, close, reports, and PUT endpoint."""

    def setUp(self) -> None:
        super().setUp()
        self.today = date(2026, 12, 5)
        self.leader = self.member("Luis Leader", user_id="u-leader")
        self.coleader = self.member("Ana CoLeader", user_id="u-coleader")
        self.member_a = self.member("Carlos Member", user_id="u-member-a")
        self.member_b = self.member("Beatriz Member", user_id="u-member-b")
        self.outsider = self.member("Outsider", user_id="u-outsider")

        self.guest_1 = self.guest("Zoe Guest")
        self.guest_2 = self.guest("Aaron Guest")

        self.ggroup = self.guest_group("Guest Group", [self.guest_1, self.guest_2])
        self.db.add_all(
            [
                SmallGroupMember.for_group(
                    self.ggroup,
                    member_id=self.leader.id,
                    role=SmallGroupRole.LEADER,
                    joined_at=date(2026, 1, 1),
                ),
                SmallGroupMember.for_group(
                    self.ggroup,
                    member_id=self.coleader.id,
                    role=SmallGroupRole.CO_LEADER,
                    joined_at=date(2026, 1, 1),
                ),
                SmallGroupMember.for_group(
                    self.ggroup,
                    member_id=self.member_a.id,
                    role=SmallGroupRole.MEMBER,
                    joined_at=date(2026, 1, 1),
                ),
            ]
        )
        self.mgroup = self.group(
            "Member Group", [self.member_a, self.member_b], leader=self.leader
        )
        self.other_guest_group = SmallGroup(name="Other Guest Group", audience=GroupAudience.GUESTS)
        self.db.add(self.other_guest_group)
        self.db.commit()

    def _client(self, actor: Member, perms: dict[str, list[str]]) -> TestClient:
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: _claims(actor, perms)
        self.addCleanup(app.dependency_overrides.clear)
        return TestClient(app)

    def test_put_roster_order_auth_scope_and_detail_order(self) -> None:
        # Without smallGroups:update -> 403
        res_403 = self._client(self.leader, READ_ONLY_PERMS).put(
            f"/small-groups/{self.ggroup.id}/roster-order",
            json={"people": []},
        )
        self.assertEqual(res_403.status_code, 403)

        # Outside group scope -> 404
        res_404 = self._client(self.outsider, LEADER_PERMS).put(
            f"/small-groups/{self.ggroup.id}/roster-order",
            json={"people": []},
        )
        self.assertEqual(res_404.status_code, 404)

        # Valid reorder interleaving guests, members, co-leader, leader
        desired = [
            {"type": "guest", "id": self.guest_1.id},
            {"type": "member", "id": self.member_a.id},
            {"type": "guest", "id": self.guest_2.id},
            {"type": "member", "id": self.leader.id},
            {"type": "member", "id": self.coleader.id},
        ]
        client = self._client(self.leader, LEADER_PERMS)
        res = client.put(f"/small-groups/{self.ggroup.id}/roster-order", json={"people": desired})
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["memberCount"], 3)
        self.assertEqual(body["guestCount"], 2)
        self.assertEqual(
            [{"type": m["person"]["type"], "id": m["person"]["id"]} for m in body["members"]],
            desired,
        )

        # GET /small-groups/{id} preserves the same unified order
        detail_res = client.get(f"/small-groups/{self.ggroup.id}")
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(
            [{"type": m["person"]["type"], "id": m["person"]["id"]} for m in detail_res.json()["members"]],
            desired,
        )

        # Positions are 0-based and dense in DB
        pos_map = get_roster_positions(self.db, self.ggroup.id)
        self.assertEqual(
            pos_map,
            {
                ("guest", self.guest_1.id): 0,
                ("member", self.member_a.id): 1,
                ("guest", self.guest_2.id): 2,
                ("member", self.leader.id): 3,
                ("member", self.coleader.id): 4,
            },
        )

        # Subsequent PUT replaces all positions atomically
        reversed_desired = list(reversed(desired))
        res2 = client.put(
            f"/small-groups/{self.ggroup.id}/roster-order",
            json={"people": reversed_desired},
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(
            [{"type": m["person"]["type"], "id": m["person"]["id"]} for m in res2.json()["members"]],
            reversed_desired,
        )

    def test_put_roster_order_409_errors(self) -> None:
        client = self._client(self.leader, ALL_PERMS)
        base = [
            {"type": "member", "id": self.leader.id},
            {"type": "member", "id": self.member_a.id},
            {"type": "member", "id": self.member_b.id},
        ]

        # Missing person -> 409 roster_changed
        res_missing = client.put(
            f"/small-groups/{self.mgroup.id}/roster-order",
            json={"people": base[:-1]},
        )
        self.assertEqual(res_missing.status_code, 409)
        self.assertEqual(res_missing.json()["code"], "roster_changed")

        # Extra person -> 409 roster_changed
        res_extra = client.put(
            f"/small-groups/{self.mgroup.id}/roster-order",
            json={"people": [*base, {"type": "member", "id": self.outsider.id}]},
        )
        self.assertEqual(res_extra.status_code, 409)
        self.assertEqual(res_extra.json()["code"], "roster_changed")

        # Duplicated person -> 409 roster_changed
        res_dup = client.put(
            f"/small-groups/{self.mgroup.id}/roster-order",
            json={"people": [base[0], base[1], base[1]]},
        )
        self.assertEqual(res_dup.status_code, 409)
        self.assertEqual(res_dup.json()["code"], "roster_changed")

        # Closed group -> 409 "This small group is closed."
        close_small_group(self.db, self.mgroup, self.today)
        res_closed = client.put(
            f"/small-groups/{self.mgroup.id}/roster-order",
            json={"people": base},
        )
        self.assertEqual(res_closed.status_code, 409)
        self.assertEqual(res_closed.json()["detail"], "This small group is closed.")

    def test_report_form_and_saved_report_follow_current_order_and_left_people_go_last(self) -> None:
        desired: list[PersonKey] = [
            ("guest", self.guest_1.id),
            ("member", self.member_a.id),
            ("guest", self.guest_2.id),
            ("member", self.leader.id),
            ("member", self.coleader.id),
        ]
        set_small_group_roster_order(self.db, self.ggroup, desired)

        # Report form (get_report_roster) follows custom order
        viewer = DraftViewer(member_id=self.leader.id, led_group_ids=frozenset())
        roster = get_report_roster(
            self.db, self.ggroup, self.today, today=self.today, viewer=viewer
        )
        self.assertEqual([p.key for p in roster.people], desired)

        # Create a submitted report with all 5 attendances
        report = SmallGroupReport(
            small_group_id=self.ggroup.id,
            meeting_date=self.today - timedelta(days=7),
            address="Home",
            held=True,
            status=ReportStatus.SUBMITTED,
            started_by_member_id=self.leader.id,
            started_at=datetime.now(UTC),
            submitted_by_member_id=self.leader.id,
            submitted_at=datetime.now(UTC),
        )
        self.db.add(report)
        self.db.flush()
        for key in desired:
            self.db.add(
                SmallGroupReportAttendance(
                    report_id=report.id,
                    member_id=key[1] if key[0] == "member" else None,
                    guest_id=key[1] if key[0] == "guest" else None,
                    attended_group=True,
                    attended_church=True,
                )
            )
        self.db.flush()

        # Saved report view follows custom order
        detail = build_report_detail(self.db, report, sees_all_observations=True, leads_group=True)
        self.assertEqual(
            [
                ("guest", a.guest_id) if a.guest_id is not None else ("member", a.member_id)
                for a in detail.attendances
            ],
            desired,
        )

        # Remove member_a: their position is deleted, so in the past report they now go last (rule 8)
        remove_small_group_member(
            self.db, self.ggroup, member_id=self.member_a.id, today=self.today
        )
        detail_after = build_report_detail(self.db, report, sees_all_observations=True, leads_group=True)
        self.assertEqual(
            [
                ("guest", a.guest_id) if a.guest_id is not None else ("member", a.member_id)
                for a in detail_after.attendances
            ],
            [
                ("guest", self.guest_1.id),
                ("guest", self.guest_2.id),
                ("member", self.leader.id),
                ("member", self.coleader.id),
                ("member", self.member_a.id),
            ],
        )

    def test_leaving_paths_delete_position_and_rejoin_puts_at_end(self) -> None:
        desired: list[PersonKey] = [
            ("guest", self.guest_1.id),
            ("member", self.member_a.id),
            ("guest", self.guest_2.id),
            ("member", self.leader.id),
            ("member", self.coleader.id),
        ]
        set_small_group_roster_order(self.db, self.ggroup, desired)

        # 1. Remove member -> deletes position; rejoining puts them at end (rule 4)
        remove_small_group_member(
            self.db, self.ggroup, member_id=self.member_a.id, today=self.today
        )
        self.assertNotIn(("member", self.member_a.id), get_roster_positions(self.db, self.ggroup.id))
        add_small_group_member(
            self.db,
            self.ggroup,
            member_id=self.member_a.id,
            role=SmallGroupRole.MEMBER,
            today=self.today,
        )
        detail = self._client(self.leader, LEADER_PERMS).get(f"/small-groups/{self.ggroup.id}").json()
        self.assertEqual(detail["members"][-1]["person"]["id"], self.member_a.id)

        # 2. Remove guest -> deletes position
        remove_guest_from_group(
            self.db,
            self.ggroup,
            guest_id=self.guest_1.id,
            left_reason=None,
            left_at=self.today,
            today=self.today,
        )
        self.assertNotIn(("guest", self.guest_1.id), get_roster_positions(self.db, self.ggroup.id))

        # 3. Move guest to another group -> deletes position in old group
        add_guest_to_group(
            self.db,
            self.other_guest_group,
            guest_id=self.guest_2.id,
            new_guest=None,
            joined_at=self.today,
            move_from_other_group=True,
            created_by_member_id=self.leader.id,
            today=self.today,
        )
        self.assertNotIn(("guest", self.guest_2.id), get_roster_positions(self.db, self.ggroup.id))

    def test_deactivate_member_and_guest_delete_open_group_positions_only(self) -> None:
        # Set order on member_group (open) and guest_group (will close guest_group first)
        set_small_group_roster_order(
            self.db,
            self.mgroup,
            [("member", self.member_b.id), ("member", self.member_a.id), ("member", self.leader.id)],
        )
        set_small_group_roster_order(
            self.db,
            self.ggroup,
            [
                ("guest", self.guest_1.id),
                ("member", self.member_a.id),
                ("guest", self.guest_2.id),
                ("member", self.leader.id),
                ("member", self.coleader.id),
            ],
        )
        close_small_group(self.db, self.ggroup, self.today)

        # Deactivate member_a -> open member_group position deleted, closed guest_group position kept!
        deactivate_member(
            self.db,
            self.member_a,
            reason=MemberInactiveReason.MOVED_AWAY,
            effective_date=self.today,
            note=None,
            changed_by_user_id="u-admin",
            today=self.today,
        )
        self.assertNotIn(("member", self.member_a.id), get_roster_positions(self.db, self.mgroup.id))
        self.assertIn(("member", self.member_a.id), get_roster_positions(self.db, self.ggroup.id))

        # Deactivate a guest in an open group -> position deleted
        g3 = self.guest("Deactivating Guest")
        self.db.add(
            SmallGroupMember.for_group(
                self.other_guest_group, guest_id=g3.id, joined_at=date(2026, 1, 1)
            )
        )
        self.db.flush()
        set_small_group_roster_order(self.db, self.other_guest_group, [("guest", g3.id)])
        deactivate_guest(
            self.db,
            g3,
            reason=GuestInactiveReason.STOPPED_ATTENDING,
            effective_date=self.today,
            note=None,
            changed_by_user_id="u-admin",
            today=self.today,
        )
        self.assertNotIn(("guest", g3.id), get_roster_positions(self.db, self.other_guest_group.id))

    def test_role_change_and_close_group_preserve_positions(self) -> None:
        order: list[PersonKey] = [
            ("member", self.member_b.id),
            ("member", self.member_a.id),
            ("member", self.leader.id),
        ]
        set_small_group_roster_order(self.db, self.mgroup, order)

        # Role change (member -> co_leader) keeps position (rule 5)
        change_small_group_member_role(
            self.db,
            self.mgroup,
            member_id=self.member_a.id,
            role=SmallGroupRole.CO_LEADER,
            today=self.today,
        )
        # Promote member_b to leader (demoting leader -> co_leader) keeps positions (rule 5)
        set_small_group_leader(
            self.db, self.mgroup, member_id=self.member_b.id, today=self.today
        )
        self.assertEqual(
            get_roster_positions(self.db, self.mgroup.id),
            {("member", self.member_b.id): 0, ("member", self.member_a.id): 1, ("member", self.leader.id): 2},
        )

        # Close group keeps positions (rule 6)
        close_small_group(self.db, self.mgroup, self.today)
        rows = self.db.scalars(
            select(SmallGroupRosterPosition).where(
                SmallGroupRosterPosition.small_group_id == self.mgroup.id
            )
        ).all()
        self.assertEqual(len(rows), 3)
