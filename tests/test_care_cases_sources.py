"""Cares as other pages see them (care spec, Part 2, stage 10): the person timeline's `care` source,
`careCase` on entries, the linked-care lookup, and what deleting a linked report does."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import select
from test_care_cases import ELDER, LEADER, OWNERS, CareRoutesTestCase

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.care_owners import OwnersUnavailableError, care_view_user_ids, clear_cache
from membership_management.api.church_time import church_today
from membership_management.data.care.models import CareCase, CareCaseEvent, CareCaseLink, CareLogSourceKind
from membership_management.data.members.models import MemberStatus
from membership_management.data.small_groups.models import SmallGroupReport, SmallGroupReportAttendance
from membership_management.data.tenancy import use_church
from membership_management.notifications.auth_server import AuthServerUnavailable

REPORT_ELDER = {**ELDER, "smallGroupReports": ["view", "viewObservations", "delete"]}


class TimelineAndLookupsTest(CareRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()

    def submitted_report(self) -> SmallGroupReport:
        report = SmallGroupReport(
            small_group_id=self.g1.id,
            meeting_date=church_today(),
            started_by_member_id=self.lena.id,
            submitted_by_member_id=self.lena.id,
            submitted_at=datetime.now(UTC),
            attendances=[
                SmallGroupReportAttendance(member_id=self.pia.id, attended_group=True, attended_church=True)
            ],
        )
        self.db.add(report)
        return report

    def timeline(self, person_id: int) -> dict:
        response = self.client.get(f"/members/{person_id}/timeline?latest=10")
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def test_the_timeline_lists_cares_the_caller_can_open(self) -> None:
        care_id = self.started(visibility="private")
        body = self.timeline(self.pia.id)
        cares = [e for e in body["entries"] if e["kind"] == "care"]
        self.assertEqual(1, body["counts"]["care"])
        self.assertEqual(
            ("started", care_id, "private"),
            (cares[0]["event"], cares[0]["care"]["id"], cares[0]["care"]["visibility"]),
        )
        self.assertEqual([self.lena.id], [o["memberId"] for o in cares[0]["care"]["owners"]])
        # Lena owns it; Luis leads the other group and can't open a private care.
        self.as_(self.luis, {**LEADER, "members": ["all", "view"], "smallGroups": ["all", "view"]})
        self.assertEqual(0, self.timeline(self.pia.id)["counts"]["care"])

    def test_a_closed_care_adds_a_closed_entry_and_a_group_hides_them(self) -> None:
        care_id = self.started()
        self.client.post(f"/care-cases/{care_id}/status", json={"status": "closed", "closingNote": "done"})
        entries = [e for e in self.timeline(self.pia.id)["entries"] if e["kind"] == "care"]
        self.assertEqual({"started", "closed"}, {e["event"] for e in entries})
        start = church_today() - timedelta(days=30)
        response = self.client.get(
            f"/members/{self.pia.id}/timeline?from={start}&to={church_today()}&smallGroupId={self.g1.id}"
        )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(0, response.json()["counts"]["care"])

    def test_the_person_never_sees_their_own_care(self) -> None:
        self.started(visibility="allLeaders")
        self.as_(self.pia, {**LEADER, "members": ["all", "view"], "smallGroups": ["all", "view"]})
        self.assertEqual(0, self.timeline(self.pia.id)["counts"]["care"])

    def test_an_entry_carries_its_care_only_for_who_can_open_it(self) -> None:
        care_id = self.started(visibility="private")
        entry = self.client.post(
            "/care-log",
            json={
                "kind": "call",
                "occurredOn": "2026-11-20",
                "text": "Spoke",
                "people": [{"memberId": self.pia.id}],
                "participants": [self.luis.id],
                "careCaseId": care_id,
            },
        ).json()
        self.assertEqual({"id": care_id, "title": "Pia is struggling", "status": "open"}, entry["careCase"])
        self.as_(self.luis, LEADER)  # named, so it sees the entry, but not the private care
        seen = self.client.get(f"/care-log/{entry['id']}").json()
        self.assertIsNone(seen["careCase"])
        self.assertIsNone(seen["visibility"])
        self.assertEqual(404, self.client.get(f"/care-cases/{care_id}").status_code)

    def test_linked_lookup_and_deleting_the_report(self) -> None:
        care_id = self.started(visibility="allLeaders")
        report = self.submitted_report()
        self.db.flush()
        link = CareCaseLink(
            care_case_id=care_id,
            source_kind=CareLogSourceKind.ATTENDANCE,
            source_report_id=report.id,
            source_member_id=self.pia.id,
            created_by_user_id="user-elder",
        )
        self.db.add(link)
        self.db.commit()
        self.as_(self.elder, REPORT_ELDER)
        rows = self.client.get(f"/care-cases/linked?reportIds={report.id},999999").json()
        self.assertEqual(
            [
                {
                    "reportId": report.id,
                    "anchor": {"type": "attendance", "memberId": self.pia.id, "guestId": None},
                    "careCase": {"id": care_id, "title": "Pia is struggling", "status": "open"},
                }
            ],
            rows,
        )
        for bad in ("", "x", ",".join(str(i) for i in range(1, 102))):
            self.assertEqual(
                "report_ids", self.client.get(f"/care-cases/linked?reportIds={bad}").json()["code"]
            )
        # Nothing for a care the caller can't open.
        self.client.patch(f"/care-cases/{care_id}", json={"visibility": "private"})
        self.as_(self.luis, LEADER)
        self.assertEqual([], self.client.get(f"/care-cases/linked?reportIds={report.id}").json())

        self.as_(self.elder, REPORT_ELDER)
        link_id = link.id
        response = self.client.delete(f"/small-group-reports/{report.id}")
        self.assertEqual(204, response.status_code, response.text)
        self.db.expire_all()
        gone = self.db.get_one(CareCaseLink, link_id)
        self.assertIsNone(gone.source_report_id)
        event = self.db.scalars(
            select(CareCaseEvent).where(
                CareCaseEvent.care_case_id == care_id, CareCaseEvent.kind == "unlinked"
            )
        ).one()
        self.assertEqual({"linkId": link_id, "reason": "reportDeleted"}, event.data)
        self.assertEqual("user-elder", self.db.get_one(CareCase, care_id).last_activity_by_user_id)

    def test_linked_lookup_omits_links_whose_source_the_caller_cannot_open(self) -> None:
        care_id = self.started(visibility="allLeaders")
        report = self.submitted_report()
        self.db.flush()
        self.db.add(
            CareCaseLink(
                care_case_id=care_id,
                source_kind=CareLogSourceKind.ATTENDANCE,
                source_report_id=report.id,
                source_member_id=self.pia.id,
                created_by_user_id="user-elder",
            )
        )
        self.db.commit()
        url = f"/care-cases/linked?reportIds={report.id}"
        # Lena leads the report's group: she opens the care and the row it was linked from.
        leader = {**LEADER, "smallGroupReports": ["view"]}
        self.as_(self.lena, leader)
        self.assertEqual([care_id], [r["careCase"]["id"] for r in self.client.get(url).json()])
        # Luis leads another group: he opens the care (all leaders) but is told nothing about that row.
        self.as_(self.luis, leader)
        self.assertEqual(200, self.client.get(f"/care-cases/{care_id}").status_code)
        self.assertEqual([], self.client.get(url).json())

    def test_removing_a_link_writes_an_event(self) -> None:
        self.as_(self.elder, REPORT_ELDER)
        care_id = self.started()
        report = self.submitted_report()
        self.db.commit()
        response = self.client.post(
            f"/care-cases/{care_id}/links",
            json={"source": {"kind": "attendance", "reportId": report.id, "memberId": self.pia.id}},
        )
        self.assertEqual(201, response.status_code, response.text)
        links = response.json()["links"]
        self.assertEqual(1, len(links))
        again = self.client.post(
            f"/care-cases/{care_id}/links",
            json={"source": {"kind": "attendance", "reportId": report.id, "memberId": self.pia.id}},
        )
        self.assertEqual((409, "already_linked"), (again.status_code, again.json()["code"]))
        removed = self.client.delete(f"/care-cases/{care_id}/links/{links[0]['id']}")
        self.assertEqual([], removed.json()["links"])
        self.assertEqual(["started", "owners", "linked", "unlinked"], self.events(care_id))


class OwnerOptionsTest(CareRoutesTestCase):
    def test_options_are_active_members_with_care_view_by_name(self) -> None:
        self.db.commit()  # the route releases its transaction before asking auth-server
        rows = self.client.get("/care-cases/owner-options").json()
        self.assertEqual(
            ["Erin Elder", "Lena Leader", "Luis Leader"], [r["name"] for r in rows]
        )  # Pia and Pablo hold no user in the allowed set
        self.assertEqual(
            [self.lena.id],
            [r["memberId"] for r in self.client.get("/care-cases/owner-options?q=lena").json()],
        )
        self.assertEqual([], self.client.get("/care-cases/owner-options?q=zzz").json())

    def test_inactive_members_are_left_out(self) -> None:
        self.lena.status = MemberStatus.INACTIVE
        self.db.commit()
        names = [r["name"] for r in self.client.get("/care-cases/owner-options").json()]
        self.assertNotIn("Lena Leader", names)

    def test_at_most_ten(self) -> None:
        users = {f"user-extra-{i}" for i in range(12)}
        for user in users:
            self.member(f"Extra {user}", user)
        self.db.commit()
        with patch(OWNERS, return_value=frozenset(users)):
            self.assertEqual(10, len(self.client.get("/care-cases/owner-options").json()))

    def test_unavailable_is_503_for_the_picker_and_for_owners(self) -> None:
        self.db.commit()
        with patch(OWNERS, side_effect=OwnersUnavailableError):
            response = self.client.get("/care-cases/owner-options")
            self.assertEqual((503, "owners_unavailable"), (response.status_code, response.json()["code"]))
            response = self.start()
            self.assertEqual((503, "owners_unavailable"), (response.status_code, response.json()["code"]))
            self.assertEqual(201, self.start(owners=[]).status_code)

    def test_adding_an_owner_is_503_when_auth_server_cannot_be_asked(self) -> None:
        # All leaders, so the second caller below opens the care and reaches the manage check.
        care_id = self.started(visibility="allLeaders")
        self.db.commit()
        with patch(OWNERS, side_effect=OwnersUnavailableError):
            response = self.client.post(f"/care-cases/{care_id}/owners", json={"memberId": self.luis.id})
        self.assertEqual((503, "owners_unavailable"), (response.status_code, response.json()["code"]))
        # A caller who opens the care but can't manage it is told so before auth-server is asked at all.
        self.as_(self.luis, LEADER)
        with patch(OWNERS, side_effect=OwnersUnavailableError) as ask:
            response = self.client.post(f"/care-cases/{care_id}/owners", json={"memberId": self.luis.id})
        self.assertEqual((403, "owner"), (response.status_code, response.json()["code"]))
        ask.assert_not_called()

    def test_the_answer_is_cached_for_a_minute(self) -> None:
        clear_cache()
        with patch("membership_management.api.care_owners.users_with_permissions", return_value=["a"]) as ask:
            self.assertEqual(frozenset({"a"}), care_view_user_ids())
            self.assertEqual(frozenset({"a"}), care_view_user_ids())
            self.assertEqual(1, ask.call_count)
            ask.assert_called_with("petra-managua", ["care:view"])
            # Another church's owners are another answer: asked again, with that church.
            with use_church(self.other_church()):
                self.assertEqual(frozenset({"a"}), care_view_user_ids())
            self.assertEqual(2, ask.call_count)
            ask.assert_called_with("petra-sur", ["care:view"])
        clear_cache()
        with (
            patch(
                "membership_management.api.care_owners.users_with_permissions",
                side_effect=AuthServerUnavailable,
            ),
            self.assertRaises(OwnersUnavailableError),
        ):
            care_view_user_ids()
        clear_cache()
