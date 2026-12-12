"""Prayer requests, stage 3: status (rule 12), updates (rule 13), the stream (rule 14), *Still praying*
(rule 16) and the report form's open list."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from prayer_support import LEADER, PrayerRoutesTestCase, days_ago

from membership_management.api.church_time import church_today
from membership_management.data.prayer.models import PrayerRequestUpdate, PrayerStatus, PrayerVisibility

if TYPE_CHECKING:
    from httpx2 import Response


class StatusTest(PrayerRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.as_(self.lena, LEADER)
        self.item = self.request(self.lena, group=self.g1, last_activity=days_ago(60))

    def status(self, **body: object) -> Response:
        return self.client.post(f"/prayer-requests/{self.item.id}/status", json=body)

    def test_answered_needs_a_kind_and_an_answer(self) -> None:
        for body in (
            {"status": "answered"},
            {"status": "answered", "answerKind": "asAsked"},
            {"status": "answered", "answerKind": "asAsked", "answer": "   "},
            {"status": "answered", "answer": "It healed"},
        ):
            response = self.status(**body)
            self.assertEqual(422, response.status_code, body)
            self.assertEqual("answer", response.json()["code"])
            self.assertIn("answer", response.json()["detail"])

    def test_answered_stores_the_answer_and_defaults_the_date_to_today(self) -> None:
        response = self.status(status="answered", answerKind="differently", answer="  A new job ")
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("answered", body["status"])
        self.assertEqual("differently", body["answerKind"])
        self.assertEqual("A new job", body["answer"])
        self.assertEqual(church_today().isoformat(), body["answeredOn"])
        event = body["stream"][0]
        self.assertEqual("statusChanged", event["kind"])
        self.assertEqual("A new job", event["text"])
        self.assertEqual("answered", event["data"]["status"])

    def test_the_answered_date_is_not_in_the_future_nor_before_the_request(self) -> None:
        future = (church_today() + timedelta(days=1)).isoformat()
        before = (self.item.requested_on - timedelta(days=1)).isoformat()
        for value in (future, before):
            response = self.status(status="answered", answerKind="asAsked", answer="Yes", answeredOn=value)
            self.assertEqual(422, response.status_code, value)
            self.assertEqual("answered_on", response.json()["code"])
        ok = self.status(
            status="answered",
            answerKind="asAsked",
            answer="Yes",
            answeredOn=self.item.requested_on.isoformat(),
        )
        self.assertEqual(200, ok.status_code)

    def test_a_status_change_is_activity_and_clears_needs_an_update(self) -> None:
        self.assertEqual(1, self.client.get("/prayer-requests/counts").json()["needsUpdate"])
        self.status(status="closed", note="Not needed any more")
        written = self.written(self.item.id)
        self.assertEqual(PrayerStatus.CLOSED, written.status)
        self.assertEqual("Not needed any more", written.closed_note)
        self.assertGreater(written.last_activity_at, days_ago(1))

    def test_pray_again_clears_the_answer_and_keeps_the_note_on_the_stream(self) -> None:
        self.status(status="answered", answerKind="asAsked", answer="Yes")
        response = self.status(status="praying", note="It came back")
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("praying", body["status"])
        self.assertIsNone(body["answer"])
        self.assertIsNone(body["answerKind"])
        self.assertIsNone(body["answeredOn"])
        self.assertEqual("It came back", body["stream"][0]["text"])
        kinds = [item["kind"] for item in body["stream"]]
        self.assertEqual(["statusChanged", "statusChanged"], kinds)

    def test_praying_a_praying_request_is_a_409(self) -> None:
        response = self.status(status="praying")
        self.assertEqual(409, response.status_code)

    def test_closed_then_pray_again_then_answered(self) -> None:
        self.status(status="closed", note="Not needed")
        self.assertEqual(200, self.status(status="praying").status_code)
        response = self.status(status="answered", answerKind="asAsked", answer="Yes")
        self.assertEqual(200, response.status_code)
        self.assertIsNone(response.json()["closedNote"])

    def test_only_a_praying_request_can_be_answered_or_closed(self) -> None:
        # Rule 12: praying -> answered | closed, and answered | closed -> praying; nothing else.
        answered = {"status": "answered", "answerKind": "asAsked", "answer": "Yes"}
        for first, second in (
            ({"status": "closed"}, answered),
            (answered, {"status": "closed"}),
            (answered, answered),
            ({"status": "closed"}, {"status": "closed"}),
        ):
            with self.subTest(first=first["status"], second=second["status"]):
                self.assertEqual(200, self.status(**first).status_code)
                response = self.status(**second)
                self.assertEqual(409, response.status_code, response.text)
                self.assertEqual("status", response.json()["code"])
                self.assertIn("Pray again first", response.json()["detail"])
                self.assertEqual(first["status"], self.written(self.item.id).status.value)
                self.assertEqual(200, self.status(status="praying").status_code)

    def test_only_who_can_change_it_changes_the_status(self) -> None:
        other = self.request(self.luis, group=self.g2)
        self.as_(self.lena, LEADER)
        # Not visible: group visibility of another group.
        self.assertEqual(
            404,
            self.client.post(f"/prayer-requests/{other.id}/status", json={"status": "closed"}).status_code,
        )
        everyone = self.request(self.luis)
        self.assertEqual(
            403,
            self.client.post(f"/prayer-requests/{everyone.id}/status", json={"status": "closed"}).status_code,
        )


class UpdatesTest(PrayerRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.as_(self.lena, LEADER)
        self.item = self.request(self.lena, group=self.g1, last_activity=days_ago(60))

    def add(self, text: str = "Surgery moved to the 15th") -> int:
        response = self.client.post(f"/prayer-requests/{self.item.id}/updates", json={"text": text})
        self.assertEqual(201, response.status_code, response.text)
        return int(response.json()["id"])

    def test_a_note_is_added_newest_first_and_counts_as_activity(self) -> None:
        first = self.add("one")
        second = self.add("two")
        detail = self.client.get(f"/prayer-requests/{self.item.id}").json()
        self.assertEqual([second, first], [item["id"] for item in detail["stream"] if item["kind"] == "note"])
        self.assertTrue(detail["stream"][0]["canEdit"])
        self.assertEqual("two", detail["lastUpdate"]["text"])
        self.assertFalse(detail["needsUpdate"])

    def test_the_text_is_one_to_two_thousand_characters(self) -> None:
        for text in ("", "   ", "x" * 2001):
            response = self.client.post(f"/prayer-requests/{self.item.id}/updates", json={"text": text})
            self.assertEqual(422, response.status_code)

    def test_the_author_edits_and_deletes_their_own_note(self) -> None:
        note_id = self.add()
        response = self.client.patch(f"/prayer-request-updates/{note_id}", json={"text": "Moved again"})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("Moved again", response.json()["text"])
        self.assertIsNotNone(response.json()["editedAt"])
        self.assertEqual(204, self.client.delete(f"/prayer-request-updates/{note_id}").status_code)
        self.db.expire_all()
        self.assertIsNone(self.db.get(PrayerRequestUpdate, note_id))

    def test_nobody_else_edits_a_note_and_events_are_never_edited(self) -> None:
        note_id = self.add()
        self.client.post(f"/prayer-requests/{self.item.id}/status", json={"status": "closed"})
        stream = self.client.get(f"/prayer-requests/{self.item.id}").json()["stream"]
        event_id = next(i["id"] for i in stream if i["kind"] == "statusChanged")
        self.as_(self.elder, {**LEADER, "prayerRequest": ["all", "view", "create", "update"]})
        self.assertEqual(
            403, self.client.patch(f"/prayer-request-updates/{note_id}", json={"text": "x"}).status_code
        )
        self.assertEqual(403, self.client.delete(f"/prayer-request-updates/{note_id}").status_code)
        self.as_(self.lena, LEADER)
        self.assertEqual(
            403, self.client.patch(f"/prayer-request-updates/{event_id}", json={"text": "x"}).status_code
        )
        detail = self.client.get(f"/prayer-requests/{self.item.id}").json()
        self.assertTrue(all(not item["canEdit"] for item in detail["stream"] if item["kind"] != "note"))

    def test_a_note_on_a_request_the_caller_cannot_open_is_a_404(self) -> None:
        note_id = self.add()
        private = self.request(self.luis, visibility=PrayerVisibility.PRIVATE)
        self.as_(self.luis, LEADER)
        self.assertEqual(
            404, self.client.patch(f"/prayer-request-updates/{note_id}", json={"text": "x"}).status_code
        )
        self.assertEqual(
            404, self.client.post(f"/prayer-requests/{self.item.id}/updates", json={"text": "x"}).status_code
        )
        self.assertEqual(404, self.client.get(f"/prayer-requests/{self.item.id}").status_code)
        self.assertEqual(200, self.client.get(f"/prayer-requests/{private.id}").status_code)


class StillPrayingTest(PrayerRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.as_(self.lena, LEADER)
        self.item = self.request(self.lena, group=self.g1, last_activity=days_ago(60))
        self.meeting = self.report(self.g1)

    def prayed(self, report_id: int | None = None) -> Response:
        return self.client.post(
            f"/prayer-requests/{self.item.id}/prayed", json={"reportId": report_id or self.meeting.id}
        )

    def test_it_records_a_prayed_event_with_the_meeting_date_and_counts_as_activity(self) -> None:
        response = self.prayed()
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        event = body["stream"][0]
        self.assertEqual("prayed", event["kind"])
        self.assertEqual({"reportId": self.meeting.id, "meetingDate": "2026-12-03"}, event["data"])
        self.assertFalse(body["needsUpdate"])

    def test_pressing_it_again_on_the_same_report_changes_nothing(self) -> None:
        self.prayed()
        before = self.written(self.item.id).last_activity_at
        response = self.prayed()
        self.assertEqual(200, response.status_code)
        self.assertEqual(1, sum(1 for i in response.json()["stream"] if i["kind"] == "prayed"))
        self.assertEqual(before, self.written(self.item.id).last_activity_at)

    def test_another_report_records_another_event(self) -> None:
        self.prayed()
        later = self.report(self.g1, date(2026, 12, 10))
        response = self.prayed(later.id)
        self.assertEqual(2, sum(1 for i in response.json()["stream"] if i["kind"] == "prayed"))

    def test_a_draft_report_counts(self) -> None:
        draft = self.report(self.g1, date(2026, 12, 17), draft=True)
        self.assertEqual(200, self.prayed(draft.id).status_code)

    def test_the_report_must_be_a_held_meeting_of_the_requests_group(self) -> None:
        other = self.report(self.g2, by=self.luis)
        response = self.prayed(other.id)
        self.assertEqual(404, response.status_code)  # outside Lena's scope
        self.as_(self.elder, {"prayerRequest": ["all", "view", "update"], "smallGroups": ["all", "view"]})
        response = self.prayed(other.id)
        self.assertEqual(422, response.status_code)
        self.assertEqual("report", response.json()["code"])
        no_meeting = self.report(self.g1, date(2026, 12, 24), held=False)
        self.assertEqual(422, self.prayed(no_meeting.id).status_code)
        self.assertEqual(404, self.prayed(999999).status_code)

    def test_only_a_praying_request_can_be_prayed_again(self) -> None:
        self.client.post(f"/prayer-requests/{self.item.id}/status", json={"status": "closed"})
        self.assertEqual(409, self.prayed().status_code)

    def test_it_needs_the_right_to_change_the_request(self) -> None:
        # Lena leads G1 but not G2: she sees an `allLeaders` request of G2, and may not change it.
        everyone = self.request(self.luis, group=self.g2, visibility=PrayerVisibility.ALL_LEADERS)
        response = self.client.post(
            f"/prayer-requests/{everyone.id}/prayed", json={"reportId": self.meeting.id}
        )
        self.assertEqual(403, response.status_code)


class OpenListTest(PrayerRoutesTestCase):
    def test_the_groups_praying_requests_newest_first_without_this_reports_own(self) -> None:
        old = self.request(self.lena, group=self.g1, requested_on=date(2026, 10, 1))
        new = self.request(self.luis, group=self.g1, requested_on=date(2026, 11, 20))
        answered = self.request(self.lena, group=self.g1, status=PrayerStatus.ANSWERED)
        other_group = self.request(self.luis, group=self.g2)
        report = self.report(self.g1)
        own = self.request(self.lena, group=self.g1)
        own.source_report_id = report.id
        self.db.flush()
        self.as_(self.lena, LEADER)
        response = self.client.get(f"/small-groups/{self.g1.id}/prayer-requests/open?reportId={report.id}")
        self.assertEqual(200, response.status_code, response.text)
        ids = [row["id"] for row in response.json()["items"]]
        self.assertEqual([new.id, old.id], ids)
        self.assertNotIn(answered.id, ids)
        self.assertNotIn(other_group.id, ids)
        # With no report, the report's own request is listed too.
        everything = self.client.get(f"/small-groups/{self.g1.id}/prayer-requests/open").json()["items"]
        self.assertIn(own.id, [row["id"] for row in everything])

    def test_it_hides_what_the_viewer_cannot_see_and_flags_still_praying(self) -> None:
        private = self.request(self.elder, group=self.g1, visibility=PrayerVisibility.PRIVATE)
        visible = self.request(self.elder, group=self.g1)
        report = self.report(self.g1)
        self.as_(self.lena, LEADER)
        self.client.post(f"/prayer-requests/{visible.id}/prayed", json={"reportId": report.id})
        rows = {
            row["id"]: row
            for row in self.client.get(
                f"/small-groups/{self.g1.id}/prayer-requests/open?reportId={report.id}"
            ).json()["items"]
        }
        self.assertNotIn(private.id, rows)
        self.assertTrue(rows[visible.id]["prayedOnThisReport"])

    def test_a_group_outside_the_scope_is_a_404(self) -> None:
        self.as_(self.lena, LEADER)
        self.assertEqual(404, self.client.get(f"/small-groups/{self.g2.id}/prayer-requests/open").status_code)
