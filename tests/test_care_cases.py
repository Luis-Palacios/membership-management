"""Cares through the routes (care spec, Part 2, stages 7 and 8): start, read, edit, status, owners, read
marks, entries inside a care, links, moving entries in, the move preview and the audience."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from sqlalchemy import select

from membership_management.api.church_time import church_today
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.care.models import (
    CareCase,
    CareCaseEvent,
    CareCaseRevision,
    CareLogEntry,
    CareLogStatus,
    CareLogVisibility,
    CareStatus,
    CareVisibility,
)

if TYPE_CHECKING:
    from httpx2 import Response

    from membership_management.data.members.models import Member

ELDER = {
    "care": ["all", "view", "create", "update"],
    "careLog": ["all", "view", "create"],
    "smallGroups": ["all", "view"],
    "members": ["all", "view"],
    "guests": ["all", "view"],
}
LEADER = {
    "care": ["view", "create", "update"],
    "careLog": ["view", "create"],
    "smallGroups": ["view"],
    "members": ["view"],
}
OWNERS = "membership_management.api.routers.care_cases.care_view_user_ids"


def in_days(days: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).isoformat()


class CareRoutesTestCase(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.elder = self.member("Erin Elder", "user-elder")
        self.lena = self.member("Lena Leader", "user-lena")
        self.luis = self.member("Luis Leader", "user-luis")
        self.pia = self.member("Pia Person", "user-pia")
        self.pablo = self.member("Pablo Person", "user-pablo")
        self.g1 = self.group("G1", [self.pia], leader=self.lena)
        self.g2 = self.group("G2", [self.pablo], leader=self.luis)
        self.perms: dict[str, list[str]] = ELDER
        self.who = self.elder
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: AuthClaims(
            sub=self.who.user_id or "", church="petra-managua", perms=self.perms
        )
        self.client = TestClient(app)
        owners = patch(OWNERS, return_value=frozenset({"user-elder", "user-lena", "user-luis"}))
        owners.start()
        self.addCleanup(owners.stop)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        super().tearDown()

    def as_(self, member: Member, perms: dict[str, list[str]]) -> None:
        self.who = member
        self.perms = perms

    def start(self, **overrides: object) -> Response:
        body: dict[str, object] = {
            "title": "Pia is struggling",
            "description": "Lost her job",
            "people": [{"memberId": self.pia.id}],
            "visibility": "peoplesLeaders",
            "nextCheckInOn": in_days(14),
            "owners": [self.lena.id],
        }
        body.update(overrides)
        # The route releases its transaction before asking auth-server for owners (a rollback): keep the
        # fixtures written so far, as a real request would find them committed.
        self.db.commit()
        return self.client.post("/care-cases", json=body)

    def started(self, **overrides: object) -> int:
        response = self.start(**overrides)
        self.assertEqual(201, response.status_code, response.text)
        return int(response.json()["id"])

    def events(self, care_id: int) -> list[str]:
        rows = self.db.scalars(
            select(CareCaseEvent).where(CareCaseEvent.care_case_id == care_id).order_by(CareCaseEvent.id)
        )
        return [event.kind.value for event in rows]

    def written(self, care_id: int) -> CareCase:
        self.db.expire_all()
        return self.db.get_one(CareCase, care_id)


class StartAndReadTest(CareRoutesTestCase):
    def test_start_returns_the_detail_with_a_started_event(self) -> None:
        response = self.start()
        self.assertEqual(201, response.status_code, response.text)
        body = response.json()
        self.assertEqual("open", body["status"])
        self.assertEqual("peoplesLeaders", body["visibility"])
        self.assertEqual([self.lena.id], [o["memberId"] for o in body["owners"]])
        self.assertFalse(body["needsOwner"])
        self.assertTrue(body["canManage"])
        self.assertEqual({"urgent": 3, "open": 14, "monitoring": 30}, body["checkInSuggestionDays"])
        kinds = [item["kind"] for item in body["stream"] if item["type"] == "event"]
        self.assertEqual({"started", "owners"}, set(kinds))

    def test_visibility_and_check_in_are_required(self) -> None:
        response = self.client.post(
            "/care-cases",
            json={
                "title": "T",
                "description": "D",
                "people": [{"memberId": self.pia.id}],
                "nextCheckInOn": in_days(3),
            },
        )
        self.assertEqual((422, "visibility"), (response.status_code, response.json()["code"]))
        response = self.start(nextCheckInOn=None)
        self.assertEqual((422, "check_in"), (response.status_code, response.json()["code"]))
        response = self.start(nextCheckInOn=in_days(-3))
        self.assertEqual("check_in", response.json()["code"])

    def test_an_owner_must_hold_care_view(self) -> None:
        response = self.start(owners=[self.pia.id])
        self.assertEqual((422, "owner"), (response.status_code, response.json()["code"]))

    def test_the_audience_reads_it_and_others_get_404(self) -> None:
        care_id = self.started()
        self.as_(self.lena, LEADER)
        self.assertEqual(200, self.client.get(f"/care-cases/{care_id}").status_code)
        self.as_(self.luis, LEADER)  # leads the other group
        self.assertEqual(404, self.client.get(f"/care-cases/{care_id}").status_code)
        self.assertEqual(404, self.client.post(f"/care-cases/{care_id}/read").status_code)

    def test_without_care_view_nothing_opens(self) -> None:
        care_id = self.started()
        self.as_(self.lena, {"careLog": ["view", "create"]})
        self.assertEqual(403, self.client.get(f"/care-cases/{care_id}").status_code)

    def test_starting_without_a_linked_member_is_409(self) -> None:
        stranger = self.member("No Link", None)
        self.as_(stranger, ELDER)
        response = self.start()
        self.assertEqual((409, "link"), (response.status_code, response.json()["code"]))


class EditStatusOwnersTest(CareRoutesTestCase):
    def test_only_a_manager_edits_and_text_changes_keep_a_revision(self) -> None:
        care_id = self.started(visibility="allLeaders")
        self.as_(self.luis, LEADER)  # opens it (allLeaders) but doesn't own it
        response = self.client.patch(f"/care-cases/{care_id}", json={"title": "New"})
        self.assertEqual((403, "owner"), (response.status_code, response.json()["code"]))
        self.as_(self.lena, LEADER)
        response = self.client.patch(
            f"/care-cases/{care_id}", json={"title": "New title", "urgent": True, "prayerSummary": "Pray"}
        )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("New title", response.json()["title"])
        self.assertTrue(response.json()["urgent"])
        revisions = self.db.scalars(
            select(CareCaseRevision).where(CareCaseRevision.care_case_id == care_id)
        ).all()
        self.assertIn("title", [r.field for r in revisions])
        self.assertTrue({"urgent", "prayer"} <= set(self.events(care_id)))

    def test_status_rules(self) -> None:
        care_id = self.started()
        response = self.client.post(f"/care-cases/{care_id}/status", json={"status": "closed"})
        self.assertEqual((422, "closing_note"), (response.status_code, response.json()["code"]))
        response = self.client.post(
            f"/care-cases/{care_id}/status", json={"status": "closed", "closingNote": "All good"}
        )
        self.assertEqual("closed", response.json()["status"])
        self.assertIsNone(response.json()["nextCheckInOn"])
        response = self.client.post(f"/care-cases/{care_id}/status", json={"status": "open"})
        self.assertEqual((422, "check_in"), (response.status_code, response.json()["code"]))
        response = self.client.post(
            f"/care-cases/{care_id}/status", json={"status": "open", "nextCheckInOn": in_days(7)}
        )
        self.assertEqual("open", response.json()["status"])
        self.assertIn("reopened", self.events(care_id))
        response = self.client.post(f"/care-cases/{care_id}/status", json={"status": "monitoring"})
        self.assertEqual("monitoring", response.json()["status"])

    def test_take_a_care_nobody_owns(self) -> None:
        care_id = self.started(owners=[])
        self.assertTrue(self.client.get(f"/care-cases/{care_id}").json()["needsOwner"])
        self.as_(self.lena, LEADER)
        response = self.client.post(f"/care-cases/{care_id}/take")
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual([self.lena.id], [o["memberId"] for o in response.json()["owners"]])
        self.as_(self.elder, ELDER)
        response = self.client.post(f"/care-cases/{care_id}/take")
        self.assertEqual((409, "has_owner"), (response.status_code, response.json()["code"]))

    def test_add_and_remove_owners(self) -> None:
        care_id = self.started()
        response = self.client.post(f"/care-cases/{care_id}/owners", json={"memberId": self.elder.id})
        self.assertEqual(201, response.status_code, response.text)
        self.assertIn("grantsAccess", response.json())
        response = self.client.post(f"/care-cases/{care_id}/owners", json={"memberId": self.elder.id})
        self.assertEqual((409, "already_owner"), (response.status_code, response.json()["code"]))
        response = self.client.delete(f"/care-cases/{care_id}/owners/{self.lena.id}")
        self.assertEqual([self.elder.id], [o["memberId"] for o in response.json()["owners"]])
        self.assertEqual(404, self.client.delete(f"/care-cases/{care_id}/owners/{self.pia.id}").status_code)

    def test_owner_removing_themselves_loses_a_private_care(self) -> None:
        care_id = self.started(visibility="private")
        self.as_(self.lena, LEADER)
        response = self.client.delete(f"/care-cases/{care_id}/owners/{self.lena.id}")
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.json()["canOpen"])
        self.assertEqual(404, self.client.get(f"/care-cases/{care_id}").status_code)

    def test_read_marks_follow_other_peoples_updates(self) -> None:
        care_id = self.started()
        self.as_(self.lena, LEADER)
        self.assertTrue(self.client.get(f"/care-cases/{care_id}").json()["unread"])
        self.assertEqual(204, self.client.post(f"/care-cases/{care_id}/read").status_code)
        self.assertFalse(self.client.get(f"/care-cases/{care_id}").json()["unread"])
        self.as_(self.elder, ELDER)
        self.client.patch(f"/care-cases/{care_id}", json={"urgent": True})
        self.as_(self.lena, LEADER)
        self.assertTrue(self.client.get(f"/care-cases/{care_id}").json()["unread"])


class EntriesInsideTest(CareRoutesTestCase):
    def entry_body(self, care_id: int, **overrides: object) -> dict[str, object]:
        body: dict[str, object] = {
            "kind": "call",
            "occurredOn": in_days(-1),
            "people": [{"memberId": self.pia.id}],
            "text": "Talked for a while",
            "careCaseId": care_id,
        }
        body.update(overrides)
        return body

    def test_an_entry_inside_a_care_has_no_visibility_and_bumps_the_care(self) -> None:
        care_id = self.started(visibility="allLeaders")
        before = self.written(care_id).last_activity_at
        self.as_(self.luis, LEADER)  # not an owner
        response = self.client.post("/care-log", json=self.entry_body(care_id))
        self.assertEqual(201, response.status_code, response.text)
        body = response.json()
        self.assertIsNone(body["visibility"])
        self.assertFalse(body["checkInMoved"])
        entry = self.db.get_one(CareLogEntry, body["id"])
        self.assertEqual(care_id, entry.care_case_id)
        self.assertIsNone(entry.visibility)
        care = self.written(care_id)
        self.assertGreater(care.last_activity_at, before)
        self.assertEqual("user-luis", care.last_activity_by_user_id)
        stream = self.client.get(f"/care-cases/{care_id}").json()["stream"]
        self.assertIn(body["id"], [i["entry"]["id"] for i in stream if i["type"] == "entry"])

    def test_the_rules_of_an_entry_inside_a_care(self) -> None:
        care_id = self.started(visibility="allLeaders")
        self.as_(self.luis, LEADER)
        response = self.client.post("/care-log", json=self.entry_body(care_id, visibility="leaders"))
        self.assertEqual((422, "visibility"), (response.status_code, response.json()["code"]))
        response = self.client.post(
            "/care-log", json=self.entry_body(care_id, people=[{"memberId": self.pablo.id}])
        )
        self.assertEqual((422, "people"), (response.status_code, response.json()["code"]))
        response = self.client.post("/care-log", json=self.entry_body(care_id, people=[]))
        self.assertEqual(201, response.status_code, response.text)
        response = self.client.post("/care-log", json=self.entry_body(care_id, nextCheckInOn=in_days(5)))
        self.assertEqual((403, "owner"), (response.status_code, response.json()["code"]))
        self.as_(self.luis, {**LEADER, "care": ["view", "create"]})
        response = self.client.post("/care-log", json=self.entry_body(care_id))
        self.assertEqual((403, "care_update"), (response.status_code, response.json()["code"]))

    def test_a_manager_moves_the_check_in_with_the_entry(self) -> None:
        care_id = self.started()
        response = self.client.post("/care-log", json=self.entry_body(care_id, nextCheckInOn=in_days(30)))
        self.assertEqual(201, response.status_code, response.text)
        body = response.json()
        self.assertTrue(body["checkInMoved"])
        self.assertEqual(in_days(30), body["nextCheckInOn"])
        self.assertEqual(in_days(30), str(self.written(care_id).next_check_in_on))

    def test_a_closed_care_refuses_a_check_in(self) -> None:
        care_id = self.started()
        self.client.post(f"/care-cases/{care_id}/status", json={"status": "closed", "closingNote": "done"})
        response = self.client.post("/care-log", json=self.entry_body(care_id, nextCheckInOn=in_days(5)))
        self.assertEqual((422, "check_in"), (response.status_code, response.json()["code"]))
        self.assertEqual(201, self.client.post("/care-log", json=self.entry_body(care_id)).status_code)

    def test_a_closed_care_row_keeps_its_closing_time_after_an_update(self) -> None:
        care_id = self.started()
        self.client.post(f"/care-cases/{care_id}/status", json={"status": "closed", "closingNote": "done"})
        closed_at = self.written(care_id).closed_at
        if closed_at is None:
            self.fail("closing did not set closed_at")
        self.assertEqual(201, self.client.post("/care-log", json=self.entry_body(care_id)).status_code)
        row = self.client.get("/care-cases?tab=closed").json()["items"][0]
        self.assertEqual(care_id, row["id"])
        self.assertEqual(closed_at, datetime.fromisoformat(row["closedAt"]))
        self.assertGreater(datetime.fromisoformat(row["lastActivityAt"]), closed_at)

    def test_a_care_the_caller_cannot_open_is_404(self) -> None:
        care_id = self.started(visibility="private")
        self.as_(self.luis, LEADER)
        self.assertEqual(404, self.client.post("/care-log", json=self.entry_body(care_id)).status_code)

    def test_editing_the_visibility_of_an_entry_inside_a_care_is_refused(self) -> None:
        care_id = self.started()
        entry_id = self.client.post("/care-log", json=self.entry_body(care_id)).json()["id"]
        response = self.client.patch(f"/care-log/{entry_id}", json={"visibility": "private"})
        self.assertEqual((422, "visibility"), (response.status_code, response.json()["code"]))

    def test_completing_a_plan_inside_a_care_bumps_the_care(self) -> None:
        care_id = self.started()
        plan = self.client.post(
            "/care-log",
            json=self.entry_body(
                care_id,
                status="planned",
                occurredOn=in_days(3),
                text="Visit her",
                participants=[self.lena.id],
            ),
        ).json()
        self.assertEqual("user-elder", self.written(care_id).last_activity_by_user_id)
        self.as_(self.lena, LEADER)
        response = self.client.post(f"/care-log/{plan['id']}/cancel", json={"reason": "no"})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("user-lena", self.written(care_id).last_activity_by_user_id)


class LinksAndMovesTest(CareRoutesTestCase):
    def loose_entry(
        self, author: Member, visibility: CareLogVisibility = CareLogVisibility.LEADERS
    ) -> CareLogEntry:
        return self.entry(author, [self.pia], participants=[self.luis], visibility=visibility)

    def test_moving_an_entry_in(self) -> None:
        care_id = self.started()
        entry = self.loose_entry(self.elder)
        response = self.client.post(
            f"/care-cases/{care_id}/links", json={"source": {"kind": "careLogEntry", "entryId": entry.id}}
        )
        self.assertEqual(201, response.status_code, response.text)
        self.db.refresh(entry)
        self.assertEqual(care_id, entry.care_case_id)
        self.assertIsNone(entry.visibility)
        self.assertEqual([self.luis.id], [p.member_id for p in entry.participants])
        self.assertIn("entryMoved", self.events(care_id))
        again = self.client.post(
            f"/care-cases/{care_id}/links", json={"source": {"kind": "careLogEntry", "entryId": entry.id}}
        )
        self.assertEqual((409, "in_care"), (again.status_code, again.json()["code"]))

    def test_only_the_author_or_an_elder_moves_an_entry(self) -> None:
        care_id = self.started(visibility="allLeaders")
        entry = self.loose_entry(self.lena)
        self.as_(self.luis, LEADER)  # a participant who sees the entry (named), not its author
        response = self.client.post(
            f"/care-cases/{care_id}/links", json={"source": {"kind": "careLogEntry", "entryId": entry.id}}
        )
        self.assertEqual((403, "author"), (response.status_code, response.json()["code"]))

    def test_care_log_all_moves_an_entry_that_is_not_theirs(self) -> None:
        care_id = self.started(visibility="allLeaders")
        entry = self.loose_entry(self.lena)  # Erin Elder holds `careLog: all`, Lena wrote it
        response = self.client.post(
            f"/care-cases/{care_id}/links", json={"source": {"kind": "careLogEntry", "entryId": entry.id}}
        )
        self.assertEqual(201, response.status_code, response.text)
        self.db.refresh(entry)
        self.assertEqual(care_id, entry.care_case_id)

    def test_the_entrys_people_must_be_the_cares(self) -> None:
        care_id = self.started()
        entry = self.entry(self.elder, [self.pablo])
        response = self.client.post(
            f"/care-cases/{care_id}/links", json={"source": {"kind": "careLogEntry", "entryId": entry.id}}
        )
        self.assertEqual((422, "people"), (response.status_code, response.json()["code"]))

    def test_starting_a_care_from_an_entry(self) -> None:
        entry = self.loose_entry(self.elder, visibility=CareLogVisibility.PRIVATE)
        response = self.start(source={"kind": "careLogEntry", "entryId": entry.id})
        self.assertEqual(201, response.status_code, response.text)
        care_id = response.json()["id"]
        self.db.refresh(entry)
        self.assertEqual(care_id, entry.care_case_id)
        started = self.db.scalars(
            select(CareCaseEvent).where(
                CareCaseEvent.care_case_id == care_id, CareCaseEvent.kind == "started"
            )
        ).one()
        self.assertEqual(entry.id, started.data["entryId"])

    def test_a_closed_care_takes_no_moves(self) -> None:
        care_id = self.started()
        self.client.post(f"/care-cases/{care_id}/status", json={"status": "closed", "closingNote": "x"})
        entry = self.loose_entry(self.elder)
        response = self.client.post(
            f"/care-cases/{care_id}/links", json={"source": {"kind": "careLogEntry", "entryId": entry.id}}
        )
        self.assertEqual((409, "closed"), (response.status_code, response.json()["code"]))

    def test_move_preview_says_whether_it_narrows_or_widens(self) -> None:
        entry = self.loose_entry(self.elder)  # visibility leaders
        url = f"/care-cases/move-preview?entryId={entry.id}"
        body = self.client.get(f"{url}&visibility=private").json()
        self.assertEqual(("leaders", "private", "narrows"), (body["before"], body["after"], body["change"]))
        self.assertEqual([self.luis.id], [p["memberId"] for p in body["participants"]])
        self.assertEqual("widens", self.client.get(f"{url}&visibility=allLeaders").json()["change"])
        self.assertEqual("same", self.client.get(f"{url}&visibility=peoplesLeaders").json()["change"])
        care_id = self.started(visibility="private")
        self.assertEqual("narrows", self.client.get(f"{url}&careCaseId={care_id}").json()["change"])
        self.assertEqual(422, self.client.get(url).status_code)
        self.assertEqual(
            404, self.client.get("/care-cases/move-preview?entryId=999999&visibility=private").status_code
        )

    def test_a_care_log_entry_cannot_be_linked_to_a_missing_source(self) -> None:
        care_id = self.started()
        response = self.client.post(
            f"/care-cases/{care_id}/links",
            json={"source": {"kind": "conversation", "conversationId": 999999}},
        )
        self.assertEqual(404, response.status_code)

    def test_status_and_enum_names_stay_camel_case(self) -> None:
        care_id = self.started()
        care = self.written(care_id)
        self.assertEqual(CareStatus.OPEN, care.status)
        self.assertEqual(CareVisibility.PEOPLES_LEADERS, care.visibility)
        self.assertEqual(CareLogStatus.DONE, CareLogStatus("done"))


class AudienceTest(CareRoutesTestCase):
    def test_a_participant_who_cannot_open_the_care_gains_it(self) -> None:
        care_id = self.started(visibility="private")
        perms = {
            "user-luis": {
                "care": ["view"],
                "careLog": ["view"],
                "smallGroups": ["view"],
                "members": ["view"],
            },
            "user-lena": {
                "care": ["view"],
                "careLog": ["view"],
                "smallGroups": ["view"],
                "members": ["view"],
            },
        }
        with patch("membership_management.api.routers.care_log.permissions_for", return_value=perms):
            response = self.client.post(
                "/care-log/audience",
                json={
                    "careCaseId": care_id,
                    "people": [{"memberId": self.pia.id}],
                    "participants": [self.luis.id, self.lena.id],
                },
            )
        self.assertEqual(200, response.status_code, response.text)
        # Lena is an owner (opens it); Luis leads the other group and the care is private.
        self.assertEqual([self.luis.id], [g["memberId"] for g in response.json()["gains"]])

    def test_the_care_must_be_openable(self) -> None:
        care_id = self.started(visibility="private")
        self.as_(self.luis, LEADER)
        response = self.client.post(
            "/care-log/audience", json={"careCaseId": care_id, "participants": [self.lena.id]}
        )
        self.assertEqual(404, response.status_code)


class ListsTest(CareRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        today = church_today()
        visible = CareVisibility.PEOPLES_LEADERS
        owner = [self.lena]
        self.urgent = self.care(
            self.elder,
            [self.pia],
            owners=owner,
            urgent=True,
            check_in=today + timedelta(days=9),
            title="Urgent",
        )
        self.overdue = self.care(
            self.elder, [self.pia], owners=owner, check_in=today - timedelta(days=4), title="Overdue"
        )
        self.due = self.care(self.elder, [self.pia], owners=owner, check_in=today, title="Due")
        self.later = self.care(
            self.elder, [self.pia], owners=owner, check_in=today + timedelta(days=9), title="Later"
        )
        self.ownerless = self.care(
            self.elder, [self.pia], check_in=today + timedelta(days=9), title="Ownerless"
        )
        self.closed = self.care(
            self.elder, [self.pia], owners=owner, status=CareStatus.CLOSED, title="Closed"
        )
        self.elsewhere = self.care(
            self.elder, [self.pablo], owners=[self.luis], visibility=visible, title="Elsewhere"
        )
        self.db.commit()

    def titles(self, query: str, who: tuple[Member, dict[str, list[str]]] | None = None) -> list[str]:
        if who is not None:
            self.as_(*who)
        response = self.client.get(f"/care-cases?{query}")
        self.assertEqual(200, response.status_code, response.text)
        return [item["title"] for item in response.json()["items"]]

    def test_attention_order_for_an_elder(self) -> None:
        self.assertEqual(
            ["Urgent", "Overdue", "Due", "Ownerless", "Elsewhere"][:3],
            self.titles("tab=attention")[:3],
        )
        self.assertNotIn("Later", self.titles("tab=attention"))
        self.assertNotIn("Closed", self.titles("tab=attention"))

    def test_a_leader_sees_her_own_and_the_ownerless_ones_she_can_open(self) -> None:
        titles = self.titles("tab=attention", (self.lena, LEADER))
        self.assertEqual(["Urgent", "Overdue", "Due", "Ownerless"], titles)

    def test_a_leader_does_not_see_other_groups_cares(self) -> None:
        self.assertNotIn("Elsewhere", self.titles("tab=open", (self.lena, LEADER)))
        self.assertIn("Elsewhere", self.titles("tab=open", (self.luis, LEADER)))

    def test_open_closed_mine_urgent_and_group(self) -> None:
        self.assertEqual(
            {"Urgent", "Overdue", "Due", "Later", "Ownerless", "Elsewhere"}, set(self.titles("tab=open"))
        )
        self.assertEqual(["Closed"], self.titles("tab=closed"))
        self.as_(self.lena, LEADER)
        self.assertEqual({"Urgent", "Overdue", "Due", "Later"}, set(self.titles("tab=open&mine=true")))
        self.assertEqual(["Urgent"], self.titles("tab=open&urgent=true"))
        self.assertEqual(200, self.client.get(f"/care-cases?tab=open&groupId={self.g1.id}").status_code)
        self.assertEqual(404, self.client.get(f"/care-cases?tab=open&groupId={self.g2.id}").status_code)
        self.assertEqual(404, self.client.get("/care-cases?tab=open&groupId=999999").status_code)

    def test_unread_follows_the_other_persons_update(self) -> None:
        self.assertEqual([], self.titles("tab=unread"))  # the elder wrote every update
        unread = self.titles("tab=unread", (self.lena, LEADER))
        self.assertEqual({"Urgent", "Overdue", "Due", "Later", "Ownerless", "Closed"}, set(unread))
        self.client.post(f"/care-cases/{self.later.id}/read")
        self.assertNotIn("Later", self.titles("tab=unread"))

    def test_paging_and_the_tab_is_required(self) -> None:
        body = self.client.get("/care-cases?tab=open&pageSize=2&page=2").json()
        self.assertEqual((6, 2, 2), (body["total"], body["page"], body["pageSize"]))
        self.assertEqual(2, len(body["items"]))
        for query in ("", "tab=prayer", "tab=nope"):
            response = self.client.get(f"/care-cases?{query}")
            self.assertEqual((422, "tab"), (response.status_code, response.json()["code"]))
        self.assertEqual(422, self.client.get("/care-cases?tab=open&pageSize=101").status_code)

    def test_a_row_carries_what_the_list_shows(self) -> None:
        body = self.client.get("/care-cases?tab=open&urgent=true").json()["items"][0]
        self.assertEqual("later", body["checkIn"])
        self.assertEqual([self.lena.id], [o["memberId"] for o in body["owners"]])
        self.assertEqual([self.g1.id], [g["id"] for g in body["groups"]])
        self.assertEqual([self.pia.id], [p["memberId"] for p in body["people"]])
        self.assertFalse(body["needsOwner"])

    def test_counts(self) -> None:
        counts = self.client.get("/care-cases/counts").json()
        self.assertEqual(
            {"attention": 4, "open": 6, "unread": 0, "prayer": 0, "closed": 1, "badge": 1},
            counts,
        )
        self.as_(self.lena, LEADER)
        counts = self.client.get("/care-cases/counts").json()
        # Own cares overdue or due: two. Ownerless doesn't count for a leader.
        self.assertEqual((4, 2), (counts["attention"], counts["badge"]))

    def test_prayer_summaries_reach_cares_the_caller_cannot_open(self) -> None:
        for care, text in ((self.later, "Pray for Pia"), (self.elsewhere, "Pray for Pablo")):
            care.prayer_summary = text
            care.prayer_summary_at = datetime.now(UTC)
            care.prayer_summary_by_member_id = self.elder.id
        self.closed.prayer_summary = "Old"
        self.closed.prayer_summary_at = datetime.now(UTC)
        self.closed.prayer_summary_by_member_id = self.elder.id
        self.db.commit()
        self.as_(self.lena, LEADER)
        rows = self.client.get("/care-cases/prayer-summaries").json()
        self.assertEqual({"Pray for Pia", "Pray for Pablo"}, {r["text"] for r in rows})
        by_text = {r["text"]: r for r in rows}
        self.assertEqual("Later", by_text["Pray for Pia"]["careCase"]["title"])
        self.assertIsNone(by_text["Pray for Pablo"]["careCase"])
        self.assertEqual(2, self.client.get("/care-cases/counts").json()["prayer"])
