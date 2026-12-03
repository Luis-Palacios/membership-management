"""Who opens a care (care spec rule 18), and what that does to the entries inside it (rules 3, 9)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from care_db_support import CareDbTestCase

from membership_management.data.care.models import CareStatus, CareVisibility
from membership_management.data.small_groups.models import SmallGroup, SmallGroupMember, SmallGroupRole

if TYPE_CHECKING:
    from membership_management.data.care.access_rules import CareLogViewer
    from membership_management.data.members.models import Member


class CareAccessTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.elder = self.member("Erin Elder", "user-elder")
        self.l1 = self.member("Lena One", "user-l1")
        self.l2 = self.member("Luis Two", "user-l2")
        self.p1 = self.member("Pia One", "user-p1")
        self.p2 = self.member("Pablo Two", "user-p2")
        self.g1 = self.group("G1", [self.p1], leader=self.l1)
        self.g2 = self.group("G2", [self.p2], leader=self.l2)
        self.guest_one = self.guest("Gus Guest")
        self.gg = self.guest_group("GG", [self.guest_one])
        self.l3 = self.member("Lola Three", "user-l3")

    def elder_viewer(self) -> CareLogViewer:
        return self.viewer(self.elder, care_all=True, care_view=True, sees_all=True)

    def leader(self, member: Member, group: SmallGroup) -> CareLogViewer:
        return self.viewer(member, group_ids=[group.id], care_view=True)

    def test_care_all_opens_every_care_and_no_view_opens_none(self) -> None:
        cares = [self.care(self.elder, [self.p1], visibility=v) for v in CareVisibility]
        self.assertEqual({c.id for c in cares}, self.open_ids(self.elder_viewer()) & {c.id for c in cares})
        nobody = self.viewer(self.l1, group_ids=[self.g1.id], care_view=False)
        self.assertEqual(set(), self.open_ids(nobody))

    def test_private_is_for_elders_and_owners_only(self) -> None:
        care = self.care(self.elder, [self.p1], visibility=CareVisibility.PRIVATE, owners=[self.l2])
        self.assertNotIn(care.id, self.open_ids(self.leader(self.l1, self.g1)))  # leads the person's group
        self.assertIn(care.id, self.open_ids(self.leader(self.l2, self.g2)))  # owner, other group
        self.assertIn(care.id, self.open_ids(self.elder_viewer()))

    def test_peoples_leaders_need_a_person_in_scope(self) -> None:
        care = self.care(self.elder, [self.p1], visibility=CareVisibility.PEOPLES_LEADERS)
        self.assertIn(care.id, self.open_ids(self.leader(self.l1, self.g1)))
        self.assertNotIn(care.id, self.open_ids(self.leader(self.l2, self.g2)))

    def test_peoples_leaders_follows_who_is_in_the_group_now(self) -> None:
        care = self.care(self.elder, [self.p2], visibility=CareVisibility.PEOPLES_LEADERS)
        viewer = self.leader(self.l1, self.g1)
        self.assertNotIn(care.id, self.open_ids(viewer))
        self.db.add(_period(self.p2, self.g1))
        self.db.flush()
        self.assertIn(care.id, self.open_ids(viewer))  # the person moved into the leader's group

    def test_guests_in_a_guest_group_are_reached_by_its_leader(self) -> None:
        care = self.care(self.elder, [], about_guests=[self.guest_one])
        leader = self.viewer(self.l3, care_view=True, guest_group_ids=[self.gg.id])
        self.assertIn(care.id, self.open_ids(leader))
        self.assertNotIn(care.id, self.open_ids(self.leader(self.l2, self.g2)))

    def test_all_leaders_is_every_viewer_with_care_view(self) -> None:
        care = self.care(self.elder, [self.p1], visibility=CareVisibility.ALL_LEADERS)
        self.assertIn(care.id, self.open_ids(self.leader(self.l2, self.g2)))
        self.assertNotIn(care.id, self.open_ids(self.viewer(self.l2, care_view=False)))

    def test_the_person_never_opens_their_own_care_except_as_owner_or_with_care_all(self) -> None:
        about_l1 = self.care(self.elder, [self.l1], visibility=CareVisibility.ALL_LEADERS)
        self.assertNotIn(about_l1.id, self.open_ids(self.leader(self.l1, self.g1)))
        owned = self.care(self.elder, [self.l1], visibility=CareVisibility.PRIVATE, owners=[self.l1])
        self.assertIn(owned.id, self.open_ids(self.leader(self.l1, self.g1)))
        everyone = self.viewer(self.l1, group_ids=[self.g1.id], care_all=True, care_view=True)
        self.assertIn(about_l1.id, self.open_ids(everyone))

    def test_losing_ownership_or_scope_closes_it_on_the_next_read(self) -> None:
        care = self.care(self.elder, [self.p1], visibility=CareVisibility.PRIVATE, owners=[self.l2])
        viewer = self.leader(self.l2, self.g2)
        self.assertIn(care.id, self.open_ids(viewer))
        self.db.delete(care.owners[0])
        self.db.flush()
        self.db.expire(care)
        self.assertNotIn(care.id, self.open_ids(viewer))

    def test_closed_cares_follow_the_same_audience(self) -> None:
        care = self.care(self.elder, [self.p1], status=CareStatus.CLOSED)
        self.assertIn(care.id, self.open_ids(self.leader(self.l1, self.g1)))
        self.assertNotIn(care.id, self.open_ids(self.leader(self.l2, self.g2)))


class EntriesInsideACareTest(CareDbTestCase):
    """Rules 3, 8, 9: an entry inside a care follows the care's audience; its participants also see it."""

    def setUp(self) -> None:
        super().setUp()
        self.elder = self.member("Erin Elder", "user-elder")
        self.l1 = self.member("Lena One", "user-l1")
        self.l2 = self.member("Luis Two", "user-l2")
        self.p1 = self.member("Pia One", "user-p1")
        self.g1 = self.group("G1", [self.p1], leader=self.l1)
        self.g2 = self.group("G2", [], leader=self.l2)
        self.care_ = self.care(self.elder, [self.p1], visibility=CareVisibility.PRIVATE, owners=[self.elder])
        self.inside = self.care_entry(self.care_, self.elder, about=[self.p1], participants=[self.l2])

    def ids(self, viewer: CareLogViewer) -> set[int]:
        return self.visible_ids(viewer)

    def test_the_care_audience_sees_the_entries_in_it(self) -> None:
        owner = self.viewer(self.elder, care_view=True, can_view=True)
        self.assertIn(self.inside.id, self.ids(owner))
        leader_of_person = self.viewer(self.l1, group_ids=[self.g1.id], care_view=True)
        self.assertNotIn(self.inside.id, self.ids(leader_of_person))  # private care: not theirs
        self.care_.visibility = CareVisibility.PEOPLES_LEADERS
        self.db.flush()
        self.assertIn(self.inside.id, self.ids(leader_of_person))

    def test_a_participant_sees_the_entry_without_the_care(self) -> None:
        participant = self.viewer(self.l2, group_ids=[self.g2.id], care_view=True)
        self.assertNotIn(self.care_.id, self.open_ids(participant))
        self.assertIn(self.inside.id, self.ids(participant))
        no_view = self.viewer(self.l2, can_view=False, care_view=False)
        self.assertIn(self.inside.id, self.ids(no_view))  # being named doesn't need a view permission

    def test_a_participant_about_themselves_still_does_not_see_it(self) -> None:
        about_l2 = self.care_entry(self.care_, self.elder, about=[self.l2], participants=[self.l2])
        self.assertNotIn(about_l2.id, self.ids(self.viewer(self.l2, care_view=True)))

    def test_the_author_always_sees_their_entry(self) -> None:
        mine = self.care_entry(self.care_, self.l2, about=[self.p1])
        self.assertIn(mine.id, self.ids(self.viewer(self.l2, care_view=True)))

    def test_care_log_all_alone_does_not_open_an_entry_inside_a_care(self) -> None:
        log_all = self.viewer(self.l2, sees_all=True, care_view=True)
        self.assertNotIn(self.care_entry(self.care_, self.elder, about=[self.p1]).id, self.ids(log_all))
        care_all = self.viewer(self.l2, care_all=True, care_view=True)
        self.assertIn(self.inside.id, self.ids(care_all))

    def test_entries_outside_a_care_are_unchanged(self) -> None:
        outside = self.entry(self.elder, [self.p1])
        self.assertIn(outside.id, self.ids(self.viewer(self.l1, group_ids=[self.g1.id])))
        self.assertNotIn(outside.id, self.ids(self.viewer(self.l2, group_ids=[self.g2.id])))

    def test_the_person_does_not_see_an_entry_about_themselves_through_the_care(self) -> None:
        self.care_.visibility = CareVisibility.ALL_LEADERS
        self.db.flush()
        about_l2 = self.care_entry(self.care_, self.elder, about=[self.l2])
        self.assertNotIn(about_l2.id, self.ids(self.viewer(self.l2, care_view=True)))
        self.assertIn(self.inside.id, self.ids(self.viewer(self.l2, care_view=True)))

    def test_naming_the_care_person_on_an_entry_with_no_people_does_not_show_it(self) -> None:
        # People are optional inside a care (rule 9); the care's own people still never see it (rule 43).
        about_the_care = self.care_entry(self.care_, self.elder, participants=[self.p1])
        self.assertNotIn(about_the_care.id, self.ids(self.viewer(self.p1, care_view=True)))
        self.assertIn(about_the_care.id, self.ids(self.viewer(self.elder, care_view=True)))


def _period(member: Member, group: SmallGroup) -> SmallGroupMember:
    return SmallGroupMember.for_group(
        group, member_id=member.id, role=SmallGroupRole.MEMBER, joined_at=date(2026, 2, 1)
    )
