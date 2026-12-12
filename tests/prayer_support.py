"""Shared fixtures for the prayer request route tests (a scratch Postgres, see `care_db_support.py`)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient

from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.prayer.models import (
    PrayerAnswerKind,
    PrayerRequest,
    PrayerRequestPerson,
    PrayerStatus,
    PrayerVisibility,
)
from membership_management.data.small_groups.models import ReportStatus, SmallGroupReport

if TYPE_CHECKING:
    from collections.abc import Sequence

    from httpx2 import Response

    from membership_management.data.members.models import Member
    from membership_management.data.small_groups.models import SmallGroup

ELDER = {
    "prayerRequest": ["all", "view", "create", "update"],
    "smallGroups": ["all", "view"],
    "smallGroupReports": ["view", "create", "update", "delete"],
    "members": ["all", "view"],
    "guests": ["all", "view"],
}
LEADER = {
    "prayerRequest": ["view", "create", "update"],
    "smallGroups": ["view"],
    "smallGroupReports": ["view", "create", "update"],
    "members": ["view"],
}
VIEW_ONLY = {"prayerRequest": ["view"], "smallGroups": ["view"]}
NOTHING: dict[str, list[str]] = {}


def days_ago(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


class PrayerRoutesTestCase(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.elder = self.member("Erin Elder", "user-elder")
        self.lena = self.member("Lena Leader", "user-lena")
        self.luis = self.member("Luis Leader", "user-luis")
        self.dina = self.member("Dina Deacon", "user-dina")
        self.pia = self.member("Pia Person", "user-pia")
        self.g1 = self.group("G1", [self.pia], leader=self.lena)
        self.g2 = self.group("G2", [], leader=self.luis)
        self.perms: dict[str, list[str]] = ELDER
        self.who = self.elder
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: AuthClaims(
            sub=self.who.user_id or "", church="petra-managua", perms=self.perms
        )
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        super().tearDown()

    def as_(self, member: Member, perms: dict[str, list[str]]) -> None:
        self.who = member
        self.perms = perms

    def request(
        self,
        author: Member,
        *,
        group: SmallGroup | None = None,
        visibility: PrayerVisibility | None = None,
        status: PrayerStatus = PrayerStatus.PRAYING,
        text: str = "For healing",
        tagged: Sequence[Member] = (),
        requested_on: date = date(2026, 11, 1),
        answered_on: date | None = None,
        last_activity: datetime | None = None,
    ) -> PrayerRequest:
        """A request written directly (the routes' own rules are tested through them)."""
        answered = status == PrayerStatus.ANSWERED
        request = PrayerRequest(
            small_group_id=group.id if group is not None else None,
            requested_on=requested_on,
            text=text,
            visibility=visibility
            or (PrayerVisibility.GROUP if group is not None else PrayerVisibility.ALL_LEADERS),
            status=status,
            answer_kind=PrayerAnswerKind.AS_ASKED if answered else None,
            answer="It healed" if answered else None,
            answered_on=(answered_on or date(2026, 12, 1)) if answered else None,
            closed_note="not needed" if status == PrayerStatus.CLOSED else None,
            author_user_id=author.user_id or f"user-{author.id}",
            author_member_id=author.id,
            people=[PrayerRequestPerson(member_id=m.id) for m in tagged],
        )
        if last_activity is not None:
            request.last_activity_at = last_activity
        self.db.add(request)
        self.db.flush()
        return request

    def report(
        self,
        group: SmallGroup,
        meeting_date: date = date(2026, 12, 3),
        *,
        by: Member | None = None,
        held: bool = True,
        draft: bool = False,
    ) -> SmallGroupReport:
        """A report written directly, with no attendance and no items."""
        member = by or self.lena
        report = SmallGroupReport(
            small_group_id=group.id,
            meeting_date=meeting_date,
            held=held,
            status=ReportStatus.DRAFT if draft else ReportStatus.SUBMITTED,
            started_by_member_id=member.id,
            submitted_by_member_id=None if draft else member.id,
            submitted_at=None if draft else datetime.now(UTC),
        )
        self.db.add(report)
        self.db.flush()
        return report

    def post_request(self, **overrides: object) -> Response:
        body: dict[str, object] = {
            "smallGroupId": None,
            "requestedOn": "2026-12-01",
            "segments": [{"type": "text", "text": "For the surgery"}],
            "others": None,
            "visibility": "allLeaders",
        }
        body.update(overrides)
        return self.client.post("/prayer-requests", json=body)

    def written(self, request_id: int) -> PrayerRequest:
        self.db.expire_all()
        return self.db.get_one(PrayerRequest, request_id)
