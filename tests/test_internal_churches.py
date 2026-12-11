"""The internal routes auth-server calls (multi-tenancy spec, contracts): creating a church and linking an
accepted invite inside the invite's church."""

from __future__ import annotations

from unittest.mock import patch

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from pydantic import SecretStr

from membership_management.api.config import api_settings
from membership_management.api.dependencies import get_members_db
from membership_management.api.main import app
from membership_management.data.churches.models import Church
from membership_management.data.tenancy import use_church

HEADERS = {"X-Internal-Token": "test-token"}
SETTINGS = {
    "timezone": "America/Lima",
    "guestGroupsEnabled": True,
    "reportReminderDay": 5,
    "reportReminderTime": "09:30",
}


class InternalChurchTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        app.dependency_overrides[get_members_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        patcher = patch.object(api_settings, "internal_api_token", SecretStr("test-token"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)
        self.db.expunge_all()

    def test_put_creates_then_updates_a_church(self) -> None:
        created = self.client.put("/internal/churches/petra-lima", json=SETTINGS, headers=HEADERS)
        self.assertEqual(200, created.status_code)
        self.assertEqual({"id": "petra-lima", **SETTINGS, "reportReminderTime": "09:30:00"}, created.json())
        changed = self.client.put(
            "/internal/churches/petra-lima", json={**SETTINGS, "timezone": "America/Bogota"}, headers=HEADERS
        )
        self.assertEqual("America/Bogota", changed.json()["timezone"])
        self.assertEqual("America/Bogota", self.db.get_one(Church, "petra-lima").timezone)

    def test_an_invalid_timezone_is_400(self) -> None:
        response = self.client.put(
            "/internal/churches/petra-lima", json={**SETTINGS, "timezone": "Mars/Base"}, headers=HEADERS
        )
        self.assertEqual((400, "invalid_timezone"), (response.status_code, response.json()["code"]))

    def test_the_token_is_required(self) -> None:
        self.assertEqual(401, self.client.put("/internal/churches/petra-lima", json=SETTINGS).status_code)

    def test_an_accepted_invite_links_inside_its_church_only(self) -> None:
        sur = self.other_church()
        with use_church(sur):
            bea = self.member("Bea Sur")
            bea.email = "bea@example.org"
            self.db.flush()
        body = {"userId": "user-bea", "email": "bea@example.org"}
        wrong = self.client.post(
            "/internal/member-links/accepted-invite",
            json={**body, "churchId": "petra-managua"},
            headers=HEADERS,
        )
        self.assertEqual({"linked": False, "memberId": None}, wrong.json())
        right = self.client.post(
            "/internal/member-links/accepted-invite", json={**body, "churchId": "petra-sur"}, headers=HEADERS
        )
        self.assertEqual({"linked": True, "memberId": bea.id}, right.json())

    def test_an_accepted_invite_needs_a_church_that_is_set_up(self) -> None:
        body = {"userId": "u", "email": "a@example.org", "churchId": "petra-nowhere"}
        response = self.client.post("/internal/member-links/accepted-invite", json=body, headers=HEADERS)
        self.assertEqual((409, "church_not_set_up"), (response.status_code, response.json()["code"]))
        missing = self.client.post(
            "/internal/member-links/accepted-invite",
            json={"userId": "u", "email": "a@example.org"},
            headers=HEADERS,
        )
        self.assertEqual(422, missing.status_code)

    def test_a_reminder_time_with_an_offset_is_refused(self) -> None:
        response = self.client.put(
            "/internal/churches/petra-lima",
            json={**SETTINGS, "reportReminderTime": "09:30+02:00"},
            headers=HEADERS,
        )
        self.assertEqual(422, response.status_code)
        self.assertIsNone(self.db.get(Church, "petra-lima"))
