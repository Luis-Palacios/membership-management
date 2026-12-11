"""A scratch Postgres for the care log tests that need real SQL.

Set `CARE_TEST_DATABASE_URL` to an empty database already migrated to head **with the owner role**
(`MEMBERS_MIGRATION_DATABASE_URL=<owner url> uv run alembic upgrade head`; the functions and extensions
come from the migrations) whose name contains "scratch" or "test". The URL itself is the **app role's**
(no BYPASSRLS, owns nothing) so Row Level Security applies, and `tests/test_rls.py` fails for a role it
doesn't. The tests only write inside transactions they roll back, but keep it off the dev database;
without the variable those tests are skipped.
"""

from __future__ import annotations

import os
import unittest
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import create_engine, select
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session

from membership_management.data import models as _models  # noqa: F401  (registers every table)
from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.models import (
    CareCase,
    CareCaseOwner,
    CareCasePerson,
    CareLogEntry,
    CareLogEntryParticipant,
    CareLogEntryPerson,
    CareLogKind,
    CareLogStatus,
    CareLogVisibility,
    CareStatus,
    CareVisibility,
    MeetingMode,
)
from membership_management.data.care.queries import care_log_visible_condition, care_visible_condition
from membership_management.data.churches.models import Church
from membership_management.data.guests.models import Guest
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import (
    GroupAudience,
    SmallGroup,
    SmallGroupMember,
    SmallGroupRole,
)
from membership_management.data.tenancy import ChurchContext, reset_current_church, set_current_church

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.engine import Engine

DATABASE_URL = os.environ.get("CARE_TEST_DATABASE_URL")


def _safe(url: str) -> bool:
    name = make_url(url).database or ""
    return "scratch" in name or "test" in name


@unittest.skipUnless(DATABASE_URL and _safe(DATABASE_URL), "CARE_TEST_DATABASE_URL (a scratch DB) not set")
class CareDbTestCase(unittest.TestCase):
    """Each test runs in a transaction that is rolled back; the tables live for the class."""

    engine: Engine
    db: Session

    @classmethod
    def setUpClass(cls) -> None:
        if DATABASE_URL is None:
            raise unittest.SkipTest("CARE_TEST_DATABASE_URL not set")
        cls.engine = create_engine(DATABASE_URL)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def setUp(self) -> None:
        # An outer transaction the session joins through savepoints: a route that commits (the note
        # routes do) only releases a savepoint, and tearDown still rolls everything back.
        self.connection = self.engine.connect()
        self.transaction = self.connection.begin()
        self.db = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        # The tests work as Petra Managua (the church the migrations seed), as a request would after
        # the tenant dependency. `other_church()` makes a second one to prove nothing crosses.
        self.church = ChurchContext.of(self.db.get_one(Church, "petra-managua"))
        self._church_token = set_current_church(self.church)

    def tearDown(self) -> None:
        reset_current_church(self._church_token)
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    # --- fixtures ---------------------------------------------------------------------------------------

    def other_church(self, church_id: str = "petra-sur") -> ChurchContext:
        """A second church (a row in `churches`), to check what one church can't see of another."""
        row = Church(
            id=church_id,
            timezone="America/Managua",
            guest_groups_enabled=False,
            report_reminder_day=6,
            report_reminder_time=time(8, 0),
        )
        self.db.add(row)
        self.db.flush()
        return ChurchContext.of(row)

    def member(self, name: str, user_id: str | None = None) -> Member:
        member = Member(name=name, user_id=user_id)
        self.db.add(member)
        self.db.flush()
        return member

    def group(
        self,
        name: str,
        members: Sequence[Member],
        *,
        left: Sequence[Member] = (),
        leader: Member | None = None,
    ) -> SmallGroup:
        group = SmallGroup(name=name, audience=GroupAudience.MEMBERS)
        self.db.add(group)
        self.db.flush()
        if leader is not None:
            self.db.add(
                SmallGroupMember.for_group(
                    group, member_id=leader.id, role=SmallGroupRole.LEADER, joined_at=date(2026, 1, 1)
                )
            )
        for member in members:
            self.db.add(
                SmallGroupMember.for_group(
                    group, member_id=member.id, role=SmallGroupRole.MEMBER, joined_at=date(2026, 1, 1)
                )
            )
        for member in left:
            self.db.add(
                SmallGroupMember.for_group(
                    group,
                    member_id=member.id,
                    role=SmallGroupRole.MEMBER,
                    joined_at=date(2026, 1, 1),
                    left_at=date(2026, 6, 1),
                )
            )
        self.db.flush()
        return group

    def guest_group(self, name: str, guests: Sequence[Guest]) -> SmallGroup:
        group = SmallGroup(name=name, audience=GroupAudience.GUESTS)
        self.db.add(group)
        self.db.flush()
        for guest in guests:
            self.db.add(SmallGroupMember.for_group(group, guest_id=guest.id, joined_at=date(2026, 1, 1)))
        self.db.flush()
        return group

    def guest(self, name: str) -> Guest:
        guest = Guest(name=name)
        self.db.add(guest)
        self.db.flush()
        return guest

    def entry(
        self,
        author: Member,
        about: Sequence[Member],
        *,
        about_guests: Sequence[Guest] = (),
        participants: Sequence[Member] = (),
        visibility: CareLogVisibility = CareLogVisibility.LEADERS,
        kind: CareLogKind = CareLogKind.CALL,
        status: CareLogStatus = CareLogStatus.DONE,
        occurred_on: date = date(2026, 11, 20),
        at: time | None = None,
        deleted: bool = False,
    ) -> CareLogEntry:
        entry = CareLogEntry(
            kind=kind,
            status=status,
            meeting_mode=MeetingMode.ONLINE if kind == CareLogKind.MEETING else None,
            occurred_on=occurred_on,
            occurred_at_time=at,
            text=None if status == CareLogStatus.PLANNED else "text",
            visibility=visibility,
            author_user_id=author.user_id or f"user-{author.id}",
            author_member_id=author.id,
            people=[
                *(CareLogEntryPerson(member_id=m.id) for m in about),
                *(CareLogEntryPerson(guest_id=g.id) for g in about_guests),
            ],
            participants=[CareLogEntryParticipant(member_id=m.id) for m in participants],
        )
        if deleted:
            entry.deleted_at = datetime.now(UTC)
        self.db.add(entry)
        self.db.flush()
        return entry

    def viewer(
        self,
        member: Member,
        *,
        sees_all: bool = False,
        can_view: bool = True,
        group_ids: Sequence[int] = (),
        care_all: bool = False,
        care_view: bool = False,
        guest_group_ids: Sequence[int] = (),
    ) -> CareLogViewer:
        """The caller as `api/care_access.py` would build them: a leader's members scope is the groups
        they lead."""
        return CareLogViewer(
            user_id=member.user_id or f"user-{member.id}",
            sees_all=sees_all,
            can_view=can_view,
            members_full=False,
            member_group_ids=frozenset(group_ids),
            guests_full=False,
            guest_group_ids=frozenset(guest_group_ids),
            member_id=member.id,
            care_all=care_all,
            care_view=care_view,
        )

    def care(
        self,
        starter: Member,
        about: Sequence[Member] = (),
        *,
        about_guests: Sequence[Guest] = (),
        owners: Sequence[Member] = (),
        visibility: CareVisibility = CareVisibility.PEOPLES_LEADERS,
        status: CareStatus = CareStatus.OPEN,
        urgent: bool = False,
        check_in: date | None = None,
        title: str = "A care",
    ) -> CareCase:
        """A care written directly (the routes' own rules are tested through them)."""
        closed = status == CareStatus.CLOSED
        now = datetime.now(UTC)
        care = CareCase(
            title=title,
            description="what is going on",
            status=status,
            urgent=urgent,
            visibility=visibility,
            next_check_in_on=None if closed else (check_in or now.date() + timedelta(days=14)),
            started_by_user_id=starter.user_id or f"user-{starter.id}",
            started_by_member_id=starter.id,
            last_activity_by_user_id=starter.user_id or f"user-{starter.id}",
            closed_at=now if closed else None,
            closed_by_user_id=starter.user_id if closed else None,
            closing_note="done" if closed else None,
            people=[
                *(CareCasePerson(member_id=m.id) for m in about),
                *(CareCasePerson(guest_id=g.id) for g in about_guests),
            ],
            owners=[
                CareCaseOwner(
                    member_id=m.id,
                    user_id=m.user_id or f"user-{m.id}",
                    added_by_user_id=starter.user_id or f"user-{starter.id}",
                )
                for m in owners
            ],
        )
        self.db.add(care)
        self.db.flush()
        return care

    def care_entry(
        self,
        care: CareCase,
        author: Member,
        *,
        about: Sequence[Member] = (),
        participants: Sequence[Member] = (),
        status: CareLogStatus = CareLogStatus.DONE,
        deleted: bool = False,
    ) -> CareLogEntry:
        """An entry inside a care (no visibility of its own, rule 9), written directly."""
        entry = self.entry(author, about, participants=participants, status=status, deleted=deleted)
        entry.care_case_id = care.id
        entry.visibility = None
        self.db.flush()
        return entry

    def open_ids(self, viewer: CareLogViewer) -> set[int]:
        """The cares the viewer can open, by the access function's SQL."""
        return set(self.db.scalars(select(CareCase.id).where(care_visible_condition(viewer))))

    def visible_ids(self, viewer: CareLogViewer) -> set[int]:
        return set(
            self.db.scalars(
                select(CareLogEntry.id).where(
                    CareLogEntry.deleted_at.is_(None), care_log_visible_condition(viewer)
                )
            )
        )
