"""Care log entries queued from a draft report, and the submit that creates them (care rules 64-72)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.church_time import church_today
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.care.models import (
    CareLogEntry,
    CareLogSourceKind,
    CareLogStatus,
    CareLogVisibility,
    ReportCareDraft,
)
from membership_management.data.small_groups.models import (
    ReportStatus,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupRole,
)

if TYPE_CHECKING:
    from httpx2 import Response

    from membership_management.data.members.models import Member

LEADER_PERMS = {
    "careLog": ["view", "create"],
    "smallGroups": ["view"],
    "smallGroupReports": ["view", "create", "update"],
}
MEETING = date(2026, 11, 15)


def claims(member: Member, perms: dict[str, list[str]] | None = None) -> AuthClaims:
    return AuthClaims(
        sub=member.user_id or "", church="petra-managua", perms=LEADER_PERMS if perms is None else perms
    )


class _Base(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.lena = self.member("Lena Leader", "user-lena")
        self.cora = self.member("Cora Coleader", "user-cora")
        self.ana = self.member("Ana Attends", "user-ana")
        self.beto = self.member("Beto Absent", "user-beto")
        self.outsider = self.member("Olga Outsider", "user-olga")
        self.sg = self.group("Group", [self.ana, self.beto], leader=self.lena)
        self.db.add(
            SmallGroupMember.for_group(
                self.sg, member_id=self.cora.id, role=SmallGroupRole.CO_LEADER, joined_at=date(2026, 1, 1)
            )
        )
        self.group("Other", [], leader=self.outsider)
        self.report = SmallGroupReport(
            small_group_id=self.sg.id,
            meeting_date=MEETING,
            status=ReportStatus.DRAFT,
            version=1,
            started_by_member_id=self.lena.id,
            started_at=datetime.now(UTC),
            attendances=[
                SmallGroupReportAttendance(member_id=m.id, attended_group=True, attended_church=True)
                for m in (self.lena, self.cora, self.ana, self.beto)
            ],
        )
        self.db.add(self.report)
        self.db.flush()
        # Routes commit; their savepoint would otherwise roll the fixtures back with a failed submit.
        self.db.commit()
        self.claims = claims(self.lena)
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.client = TestClient(app)
        rate_limit_module._storage.reset()  # the submit is limited to 20 a minute per user

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        super().tearDown()

    def as_(self, member: Member, perms: dict[str, list[str]] | None = None) -> None:
        self.claims = claims(member, perms)

    @property
    def url(self) -> str:
        return f"/small-group-reports/{self.report.id}/care-drafts"

    def body(self, **changes: object) -> dict[str, Any]:
        body: dict[str, Any] = {
            "row": {"memberId": self.beto.id},
            "kind": "call",
            "status": "planned",
            "occurredOn": (church_today() + timedelta(days=3)).isoformat(),
            "occurredAtTime": "18:30",
            "people": [{"memberId": self.beto.id}],
            "text": "Ask how he is",
        }
        body.update(changes)
        return body

    def queue(self, **changes: object) -> Response:
        return self.client.post(self.url, json=self.body(**changes))

    def submit(self, *, drop: bool | None = None) -> Response:
        self.db.refresh(self.report)
        body: dict[str, object] = {"version": self.report.version}
        if drop is not None:
            body["dropUnreachable"] = drop
        return self.client.post(f"/small-group-reports/{self.report.id}/submit", json=body)

    def edit_payload(self, draft_id: int, **changes: object) -> None:
        draft = self.db.get(ReportCareDraft, draft_id)
        if draft is None:
            raise AssertionError("the draft should exist")
        draft.payload = {**draft.payload, **changes}
        self.db.commit()

    def count(self, model: type) -> int:
        return self.db.scalar(select(func.count()).select_from(model)) or 0


class QueueRouteTest(_Base):
    def test_a_queued_entry_cannot_go_inside_a_care(self) -> None:
        response = self.queue(careCaseId=1)
        self.assertEqual((422, "care_case"), (response.status_code, response.json()["code"]))
        self.assertEqual(0, self.count(ReportCareDraft))

    def test_queue_list_edit_and_delete_as_the_writer(self) -> None:
        created = self.queue()
        self.assertEqual(201, created.status_code, created.text)
        draft = created.json()
        self.assertEqual({"memberId": self.beto.id}, draft["row"])
        self.assertEqual("call", draft["kind"])
        self.assertEqual("planned", draft["status"])
        self.assertEqual("18:30", draft["occurredAtTime"])
        self.assertEqual("leaders", draft["visibility"])
        self.assertEqual("Beto Absent", draft["people"][0]["name"])
        self.assertEqual([], draft["participants"])
        self.assertIn("createdAt", draft)
        self.assertIn("updatedAt", draft)

        self.queue(kind="message", occurredAtTime=None, text="Hi")
        listed = self.client.get(self.url).json()
        self.assertEqual(["call", "message"], [d["kind"] for d in listed])

        patched = self.client.patch(
            f"{self.url}/{draft['id']}",
            json={
                k: v for k, v in self.body(text="Changed", participants=[self.cora.id]).items() if k != "row"
            },
        )
        self.assertEqual(200, patched.status_code, patched.text)
        self.assertEqual("Changed", patched.json()["text"])
        self.assertEqual(
            [{"memberId": self.cora.id, "name": "Cora Coleader"}], patched.json()["participants"]
        )
        self.assertEqual({"memberId": self.beto.id}, patched.json()["row"])

        self.assertEqual(204, self.client.delete(f"{self.url}/{draft['id']}").status_code)
        self.assertEqual(1, len(self.client.get(self.url).json()))

    def test_planned_message_is_accepted(self) -> None:
        self.assertEqual(201, self.queue(kind="message").status_code)

    def test_a_co_leader_sees_and_touches_nothing_of_the_others(self) -> None:
        draft = self.queue().json()
        self.as_(self.cora)
        self.assertEqual([], self.client.get(self.url).json())
        self.assertEqual(404, self.client.patch(f"{self.url}/{draft['id']}", json=self.body()).status_code)
        self.assertEqual(404, self.client.delete(f"{self.url}/{draft['id']}").status_code)
        self.assertEqual(1, self.db.scalar(select(func.count()).select_from(ReportCareDraft)))

    def test_someone_who_cannot_see_the_draft_gets_404(self) -> None:
        self.as_(self.outsider)
        self.assertEqual(404, self.client.get(self.url).status_code)
        self.assertEqual(404, self.queue().status_code)

    def test_needs_create_and_a_linked_member(self) -> None:
        self.as_(self.lena, {**LEADER_PERMS, "careLog": ["view"]})
        self.assertEqual(403, self.queue().status_code)
        self.claims = AuthClaims(sub="nobody", church="petra-managua", perms=LEADER_PERMS)
        response = self.queue()
        self.assertEqual(409, response.status_code)
        self.assertEqual("link", response.json()["code"])

    def test_row_must_be_on_the_attendance_list(self) -> None:
        response = self.queue(row={"memberId": self.outsider.id})
        self.assertEqual(422, response.status_code)
        self.assertEqual("row", response.json()["code"])
        both = self.queue(row={"memberId": self.ana.id, "guestId": 1})
        self.assertEqual("row", both.json()["code"])

    def test_at_most_twenty_per_writer(self) -> None:
        for _ in range(20):
            self.assertEqual(201, self.queue().status_code)
        response = self.queue()
        self.assertEqual(422, response.status_code)
        self.assertEqual("too_many", response.json()["code"])
        self.as_(self.cora)
        self.assertEqual(201, self.queue().status_code)

    def test_validates_as_the_care_log_does(self) -> None:
        past = self.queue(occurredOn=(church_today() - timedelta(days=1)).isoformat())
        self.assertEqual("date", past.json()["code"])
        no_people = self.queue(people=[])
        self.assertEqual("people", no_people.json()["code"])
        done_no_text = self.queue(status="done", occurredOn=MEETING.isoformat(), text=None)
        self.assertEqual("text", done_no_text.json()["code"])
        planned_heard = self.queue(kind="heard", heardFrom="someone")
        self.assertEqual("kind_status", planned_heard.json()["code"])
        # Someone out of the writer's scope: a plain 404, as on POST /care-log.
        self.assertEqual(404, self.queue(people=[{"memberId": self.outsider.id}]).status_code)

    def test_a_done_entry_keeps_the_meeting_date(self) -> None:
        response = self.queue(status="done", occurredOn=MEETING.isoformat())
        self.assertEqual(201, response.status_code, response.text)
        self.assertEqual(MEETING.isoformat(), response.json()["occurredOn"])

    def test_a_submitted_report_refuses_writes(self) -> None:
        draft = self.queue().json()
        self.assertEqual(200, self.submit().status_code)
        for response in (
            self.queue(),
            self.client.patch(f"{self.url}/{draft['id']}", json=self.body()),
            self.client.delete(f"{self.url}/{draft['id']}"),
        ):
            self.assertEqual(409, response.status_code)
            self.assertEqual("submitted", response.json()["code"])


class SubmitTest(_Base):
    def test_submit_creates_the_entries_of_both_writers_in_one_transaction(self) -> None:
        self.queue()
        self.queue(kind="message", occurredAtTime=None, text="Hola")
        self.as_(self.cora)
        self.queue(row={"memberId": self.ana.id}, people=[{"memberId": self.ana.id}], kind="visit")
        self.as_(self.lena)

        response = self.submit()
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(2, body["careEntriesCreated"])
        self.assertEqual("submitted", body["status"])
        self.assertEqual(0, self.db.scalar(select(func.count()).select_from(ReportCareDraft)))

        entries = list(self.db.scalars(select(CareLogEntry).order_by(CareLogEntry.id)))
        self.assertEqual(3, len(entries))
        self.assertEqual(
            {("user-lena", "call"), ("user-lena", "message"), ("user-cora", "visit")},
            {(e.author_user_id, e.kind.value) for e in entries},
        )
        for entry in entries:
            self.assertEqual(CareLogSourceKind.ATTENDANCE, entry.source_kind)
            self.assertEqual(self.report.id, entry.source_report_id)
        self.assertEqual(
            {self.beto.id, self.ana.id}, {e.source_member_id for e in entries if e.source_member_id}
        )

    def test_other_report_routes_do_not_carry_the_count(self) -> None:
        self.assertEqual(200, self.submit().status_code)
        detail = self.client.get(f"/small-group-reports/{self.report.id}")
        self.assertEqual(200, detail.status_code)
        self.assertNotIn("careEntriesCreated", detail.json())

    def test_submit_without_queued_entries_reports_zero(self) -> None:
        response = self.submit()
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(0, response.json()["careEntriesCreated"])

    def test_one_bad_entry_stops_the_submit_and_keeps_the_queue(self) -> None:
        good = self.queue().json()
        self.as_(self.cora)
        bad = self.queue(row={"memberId": self.ana.id}, people=[{"memberId": self.ana.id}]).json()
        # It was fine when queued; by the submit it has no text, which is a done entry's (any code would do).
        self.edit_payload(bad["id"], status="done", text=None, occurredOn=MEETING.isoformat())
        self.as_(self.lena)

        response = self.submit()
        self.assertEqual(422, response.status_code, response.text)
        body = response.json()
        self.assertEqual("care_draft", body["code"])
        self.assertEqual(bad["id"], body["draftId"])
        self.assertEqual({"memberId": self.cora.id, "name": "Cora Coleader"}, body["writer"])
        self.assertEqual({"memberId": self.ana.id, "name": "Ana Attends"}, body["person"])
        self.assertEqual("text", body["reason"])
        self.assertFalse(body["droppable"])
        self.assertIn("detail", body)

        self.db.expire_all()
        self.assertEqual(ReportStatus.DRAFT, self.db.get(SmallGroupReport, self.report.id).status)  # ty: ignore[missing-union-attribute]
        self.assertEqual(0, self.db.scalar(select(func.count()).select_from(CareLogEntry)))
        self.assertEqual(2, self.db.scalar(select(func.count()).select_from(ReportCareDraft)))
        self.assertIn(good["id"], set(self.db.scalars(select(ReportCareDraft.id))))

    def test_a_plan_whose_day_has_passed_is_still_created(self) -> None:
        past = (church_today() - timedelta(days=2)).isoformat()
        # Queuing and editing still refuse a past plan.
        self.assertEqual("date", self.queue(occurredOn=past).json().get("code"))
        draft = self.queue().json()
        patch = {k: v for k, v in self.body(occurredOn=past).items() if k != "row"}
        self.assertEqual("date", self.client.patch(f"{self.url}/{draft['id']}", json=patch).json()["code"])
        self.edit_payload(draft["id"], occurredOn=past)
        response = self.submit()
        self.assertEqual(200, response.status_code, response.text)
        entry = self.db.scalars(select(CareLogEntry)).one()
        self.assertEqual(CareLogStatus.PLANNED, entry.status)
        self.assertEqual(church_today() - timedelta(days=2), entry.occurred_on)

    def coleader_draft(self) -> int:
        self.as_(self.cora)
        draft_id = self.queue(row={"memberId": self.ana.id}, people=[{"memberId": self.ana.id}]).json()["id"]
        self.as_(self.lena)
        return draft_id

    def assert_droppable_then_dropped(self, reason: str, draft_id: int) -> None:
        refused = self.submit()
        self.assertEqual(422, refused.status_code, refused.text)
        self.assertEqual("care_draft", refused.json()["code"])
        self.assertEqual(reason, refused.json()["reason"])
        self.assertTrue(refused.json()["droppable"])
        self.assertEqual(draft_id, refused.json()["draftId"])
        self.assertEqual(0, self.count(CareLogEntry))
        self.assertEqual(2, self.count(ReportCareDraft))
        # `dropUnreachable: false` is the default.
        self.assertEqual(422, self.submit(drop=False).status_code)

        dropped = self.submit(drop=True)
        self.assertEqual(200, dropped.status_code, dropped.text)
        self.assertEqual(1, dropped.json()["careEntriesCreated"])
        self.assertEqual(["user-lena"], [e.author_user_id for e in self.db.scalars(select(CareLogEntry))])
        self.assertEqual(0, self.count(ReportCareDraft))

    def test_an_entry_whose_writer_is_no_longer_linked_can_be_dropped(self) -> None:
        self.queue()
        cora_draft = self.coleader_draft()
        self.cora.user_id = None
        self.db.commit()
        self.assert_droppable_then_dropped("link", cora_draft)

    def test_an_entry_whose_writer_can_no_longer_see_the_draft_can_be_dropped(self) -> None:
        self.queue()
        cora_draft = self.coleader_draft()
        membership = self.db.scalars(
            select(SmallGroupMember).where(SmallGroupMember.member_id == self.cora.id)
        ).one()
        membership.left_at = date(2026, 11, 20)  # after the meeting, so the attendance still matches
        self.db.commit()
        self.assert_droppable_then_dropped("not_visible", cora_draft)

    def test_an_entry_about_someone_the_writer_no_longer_reaches_can_be_dropped(self) -> None:
        self.queue()
        cora_draft = self.coleader_draft()
        draft = self.db.get(ReportCareDraft, cora_draft)
        if draft is None:
            raise AssertionError("the draft should exist")
        draft.author_perms = {}
        self.db.commit()
        self.assert_droppable_then_dropped("people", cora_draft)

    def test_a_failure_that_cannot_be_dropped_is_reported_first_and_still_fails(self) -> None:
        self.queue()
        bad = self.queue(kind="message", text="Hi").json()["id"]
        self.edit_payload(bad, status="done", text=None, occurredOn=MEETING.isoformat())
        cora_draft = self.coleader_draft()
        self.cora.user_id = None
        self.db.commit()
        for drop in (None, True):
            response = self.submit(drop=drop)
            self.assertEqual(422, response.status_code, response.text)
            body = response.json()
            self.assertEqual(bad, body["draftId"])
            self.assertEqual("text", body["reason"])
            self.assertFalse(body["droppable"])
        self.assertEqual(3, self.count(ReportCareDraft))
        self.assertIn(cora_draft, set(self.db.scalars(select(ReportCareDraft.id))))
        self.assertEqual(0, self.count(CareLogEntry))

    def test_a_person_who_left_the_roster_is_still_a_valid_source(self) -> None:
        # With `members: all` the person stays in the writer's reach after leaving the group.
        self.as_(self.lena, {**LEADER_PERMS, "members": ["view", "all"]})
        self.queue()
        beto_row = self.db.scalars(
            select(SmallGroupReportAttendance).where(SmallGroupReportAttendance.member_id == self.beto.id)
        ).one()
        # Not on the roster any more: the report's own attendance would then mismatch, so remove both.
        membership = self.db.scalars(
            select(SmallGroupMember).where(SmallGroupMember.member_id == self.beto.id)
        ).one()
        membership.left_at = date(2026, 11, 1)
        self.db.delete(beto_row)
        self.db.commit()
        self.as_(self.lena)
        response = self.submit()
        self.assertEqual(200, response.status_code, response.text)
        entry = self.db.scalars(select(CareLogEntry)).one()
        self.assertEqual(self.beto.id, entry.source_member_id)

    def test_a_writer_who_no_longer_reaches_the_person_fails_with_reason_people(self) -> None:
        self.queue()
        draft = self.db.scalars(select(ReportCareDraft)).one()
        draft.author_perms = {}  # what they last saved with left them no scope at all
        self.db.commit()
        response = self.submit()
        self.assertEqual(422, response.status_code)
        self.assertEqual("people", response.json()["reason"])


class ReportCareLogTest(_Base):
    @property
    def care_log_url(self) -> str:
        return f"/small-group-reports/{self.report.id}/care-log"

    def test_a_draft_has_none_yet(self) -> None:
        self.assertEqual(404, self.client.get(self.care_log_url).status_code)

    def test_lists_the_entries_that_came_from_the_report_in_order(self) -> None:
        self.queue(occurredOn=(church_today() + timedelta(days=5)).isoformat())
        self.queue(kind="message", occurredOn=(church_today() + timedelta(days=2)).isoformat(), text="Hi")
        self.as_(self.cora)
        self.queue(
            row={"memberId": self.ana.id},
            people=[{"memberId": self.ana.id}],
            kind="visit",
            occurredOn=(church_today() + timedelta(days=2)).isoformat(),
            occurredAtTime=None,
        )
        self.as_(self.lena)
        self.assertEqual(200, self.submit().status_code)
        # Not from this report, not from its rows or sections, and cancelled ones are never listed.
        self.entry(self.lena, [self.beto])
        cancelled = self.db.scalars(select(CareLogEntry).where(CareLogEntry.kind == "message")).one()
        cancelled_copy = self.entry(self.lena, [self.beto], kind=cancelled.kind)
        cancelled_copy.source_kind = CareLogSourceKind.ATTENDANCE
        cancelled_copy.source_report_id = self.report.id
        cancelled_copy.source_member_id = self.beto.id
        cancelled_copy.status = CareLogStatus.CANCELLED
        self.db.commit()

        response = self.client.get(self.care_log_url)
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(["visit", "message", "call"], [e["kind"] for e in body])
        self.assertEqual(self.report.id, body[0]["source"]["reportId"])
        self.assertEqual("attendance", body[0]["source"]["kind"])

    def test_only_what_the_caller_sees(self) -> None:
        self.queue()
        self.assertEqual(200, self.submit().status_code)
        # Cora leads the group too, so a leaders entry about Beto is hers to see.
        self.as_(self.cora)
        self.assertEqual(1, len(self.client.get(self.care_log_url).json()))
        # A private one by Lena is hidden from her, with no hint.
        entry = self.db.scalars(select(CareLogEntry)).one()
        entry.visibility = CareLogVisibility.PRIVATE
        self.db.commit()
        self.assertEqual([], self.client.get(self.care_log_url).json())
        # Out of the report's group: the report doesn't exist for them.
        self.as_(self.outsider)
        self.assertEqual(404, self.client.get(self.care_log_url).status_code)
        # Without `careLog: view`.
        self.as_(self.lena, {**LEADER_PERMS, "careLog": []})
        self.assertEqual(403, self.client.get(self.care_log_url).status_code)


class CascadeTest(_Base):
    def test_deleting_the_report_deletes_its_queue(self) -> None:
        self.queue()
        self.assertEqual(1, self.db.scalar(select(func.count()).select_from(ReportCareDraft)))
        self.db.execute(delete(SmallGroupReportAttendance))
        self.db.execute(delete(SmallGroupReport).where(SmallGroupReport.id == self.report.id))
        self.assertEqual(0, self.db.scalar(select(func.count()).select_from(ReportCareDraft)))
