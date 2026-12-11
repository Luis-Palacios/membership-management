"""The composite keys (multi-tenancy spec, rules 24 and 25): the database itself refuses a reference across
churches, and what is unique is unique within a church."""

from __future__ import annotations

from datetime import date

from care_db_support import CareDbTestCase
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from membership_management.data.small_groups.models import SmallGroupMember, SmallGroupRole
from membership_management.data.tenancy import use_church


class TenantKeysTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sur = self.other_church()
        self.ana = self.member("Ana Managua", "user-ana")
        with use_church(self.sur):
            self.bea = self.member("Bea Sur", "user-bea")

    def test_a_foreign_key_refuses_a_row_of_another_church(self) -> None:
        group = self.group("Norte", [])
        row = SmallGroupMember.for_group(
            group, member_id=self.bea.id, role=SmallGroupRole.MEMBER, joined_at=date(2026, 1, 1)
        )
        self.db.add(row)
        with self.assertRaises(IntegrityError) as raised, self.db.begin_nested():
            self.db.flush()
        self.assertIn("foreign key", str(raised.exception).lower())

    def test_the_same_member_in_the_same_church_is_fine(self) -> None:
        group = self.group("Norte", [self.ana])
        self.assertEqual(1, len(list(self.db.scalars(select(SmallGroupMember)))))
        self.assertEqual(group.church_id, self.ana.church_id)

    def test_a_user_links_to_one_member_per_church(self) -> None:
        with use_church(self.sur):
            twin = self.member("Ana in Sur", "user-ana")
        self.assertEqual("petra-sur", twin.church_id)
        with self.assertRaises(IntegrityError), self.db.begin_nested():
            self.member("Ana again", "user-ana")

    def test_an_email_can_repeat_across_churches_not_within_one(self) -> None:
        self.ana.email = "same@example.org"
        self.db.flush()
        with use_church(self.sur):
            self.bea.email = "SAME@example.org"
            self.db.flush()
        with self.assertRaises(IntegrityError), self.db.begin_nested():
            self.member("Dup").email = "same@example.org"
            self.db.flush()
