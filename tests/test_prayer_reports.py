"""Prayer requests, stage 4: reports feed requests (rules 5 to 10) and show them (rule 21)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from prayer_support import ELDER, LEADER, PrayerRoutesTestCase
from sqlalchemy import select

from membership_management.api import rate_limit as rate_limit_module
from membership_management.data.prayer.models import (
    PrayerRequest,
    PrayerRequestUpdate,
    PrayerStatus,
    PrayerUpdateKind,
    PrayerVisibility,
)
from membership_management.data.small_groups.models import SmallGroupReportItem

if TYPE_CHECKING:
    from httpx2 import Response

MEETING = "2026-12-03"


def text(value: str) -> dict[str, object]:
    return {"segments": [{"type": "text", "text": value}]}


class ReportRoutesTestCase(PrayerRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()  # report writes are limited per user and minute
        self.as_(self.lena, LEADER)

    def attendances(self) -> list[dict[str, object]]:
        return [
            {"memberId": m.id, "attendedGroup": True, "attendedChurch": True} for m in (self.lena, self.pia)
        ]

    def body(
        self,
        prayer: list[dict[str, object]] | None = None,
        praise: list[dict[str, object]] | None = None,
        follow_up: list[dict[str, object]] | None = None,
        *,
        status: str = "submitted",
        version: int | None = None,
        meeting_date: str = MEETING,
    ) -> dict[str, object]:
        body: dict[str, object] = {
            "held": True,
            "meetingDate": meeting_date,
            "status": status,
            "sections": {"prayer": prayer or [], "praise": praise or [], "followUp": follow_up or []},
            "attendances": self.attendances(),
        }
        if version is not None:
            body["version"] = version
        return body

    def file(self, **kwargs: Any) -> Response:  # noqa: ANN401
        return self.client.post(f"/small-groups/{self.g1.id}/reports", json=self.body(**kwargs))

    def filed(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        response = self.file(**kwargs)
        self.assertEqual(201, response.status_code, response.text)
        return response.json()

    def edit(self, report: dict[str, Any], **kwargs: Any) -> Response:  # noqa: ANN401
        return self.client.patch(
            f"/small-group-reports/{report['id']}",
            json=self.body(version=report["version"], **kwargs),
        )

    def edited(self, report: dict[str, Any], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        response = self.edit(report, **kwargs)
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def requests_of(self, report_id: object) -> list[PrayerRequest]:
        self.db.expire_all()
        return list(
            self.db.scalars(
                select(PrayerRequest)
                .where(PrayerRequest.source_report_id == report_id)
                .order_by(PrayerRequest.id)
            )
        )

    def all_requests(self) -> list[PrayerRequest]:
        self.db.expire_all()
        return list(self.db.scalars(select(PrayerRequest).order_by(PrayerRequest.id)))

    def link(self, item: dict[str, Any]) -> Any:  # noqa: ANN401
        return item["prayerRequestId"]

    def events_of(self, request_id: int) -> list[str]:
        self.db.expire_all()
        rows = self.db.scalars(
            select(PrayerRequestUpdate)
            .where(PrayerRequestUpdate.prayer_request_id == request_id)
            .order_by(PrayerRequestUpdate.id)
        )
        return [row.kind.value for row in rows]


class CreateFromReportTest(ReportRoutesTestCase):
    def test_every_prayer_item_of_a_submitted_report_becomes_a_request(self) -> None:
        tagged = {
            "segments": [
                {"type": "text", "text": "For "},
                {"type": "person", "person": {"type": "member", "id": self.pia.id}},
            ]
        }
        report = self.filed(
            prayer=[text("Healing for Ana"), tagged], praise=[text("A new job")], follow_up=[text("Visit")]
        )
        requests = self.requests_of(report["id"])
        self.assertEqual(2, len(requests))
        first, second = requests
        self.assertEqual("Healing for Ana", first.text)
        self.assertEqual(self.g1.id, first.small_group_id)
        self.assertEqual(MEETING, first.requested_on.isoformat())
        self.assertEqual(PrayerVisibility.GROUP, first.visibility)
        self.assertEqual(PrayerStatus.PRAYING, first.status)
        self.assertEqual((self.lena.id, "user-lena"), (first.author_member_id, first.author_user_id))
        self.assertEqual([self.pia.id], [p.member_id for p in second.people])
        self.assertEqual(["created"], self.events_of(first.id))
        sections = report["sections"]  # type: ignore[index]
        self.assertEqual([r.id for r in requests], [self.link(i) for i in sections["prayer"]])
        self.assertEqual(
            {"id": first.id, "status": "praying", "answerKind": None}, sections["prayer"][0]["prayerRequest"]
        )
        # Praise and follow-up create nothing.
        self.assertIsNone(sections["praise"][0]["prayerRequest"])
        self.assertIsNone(self.link(sections["praise"][0]))
        self.assertIsNone(self.link(sections["followUp"][0]))
        stream = self.client.get(f"/prayer-requests/{first.id}").json()["stream"]
        self.assertEqual({"reportId": report["id"], "meetingDate": MEETING}, stream[0]["data"])

    def test_the_new_request_is_visible_to_the_groups_leaders_and_elders_only(self) -> None:
        report = self.filed(prayer=[text("Healing")])
        request_id = self.link(report["sections"]["prayer"][0])  # type: ignore[index]
        self.assertEqual(200, self.client.get(f"/prayer-requests/{request_id}").status_code)
        self.as_(self.luis, LEADER)
        self.assertEqual(404, self.client.get(f"/prayer-requests/{request_id}").status_code)
        self.as_(self.elder, ELDER)
        self.assertEqual(200, self.client.get(f"/prayer-requests/{request_id}").status_code)

    def test_a_draft_creates_nothing_not_even_when_auto_saved(self) -> None:
        draft = self.filed(prayer=[text("Healing")], status="draft")
        self.assertEqual([], self.all_requests())
        self.assertIsNone(self.link(draft["sections"]["prayer"][0]))  # type: ignore[index]
        draft = self.edited(draft, prayer=[text("Healing"), text("Rain")], status="draft")
        self.assertEqual([], self.all_requests())
        response = self.client.post(
            f"/small-group-reports/{draft['id']}/submit", json={"version": draft["version"]}
        )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(["Healing", "Rain"], [r.text for r in self.requests_of(draft["id"])])
        self.assertEqual(
            [r.id for r in self.requests_of(draft["id"])],
            [self.link(i) for i in response.json()["sections"]["prayer"]],
        )

    def test_a_no_meeting_creates_nothing(self) -> None:
        response = self.client.post(
            f"/small-groups/{self.g1.id}/reports",
            json={"held": False, "meetingDate": MEETING, "notHeldReason": "Rain"},
        )
        self.assertEqual(201, response.status_code, response.text)
        self.assertEqual([], self.all_requests())


class EditTest(ReportRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.meeting = self.filed(prayer=[text("One"), text("Two")])
        self.ids = [self.link(i) for i in self.meeting["sections"]["prayer"]]  # type: ignore[index]

    def prayer(self, report: dict[str, Any]) -> list[dict[str, object]]:
        return [
            {**text_item, "prayerRequestId": self.link(item)}
            for item, text_item in zip(
                report["sections"]["prayer"],  # type: ignore[index]
                [text("One"), text("Two")],
                strict=False,
            )
        ]

    def test_an_item_with_its_id_gives_the_request_its_new_text_and_tags(self) -> None:
        tagged = {
            "segments": [
                {"type": "text", "text": "One for "},
                {"type": "person", "person": {"type": "member", "id": self.pia.id}},
            ],
            "prayerRequestId": self.ids[0],
        }
        report = self.edited(self.meeting, prayer=[tagged, {**text("Two"), "prayerRequestId": self.ids[1]}])
        self.assertEqual(self.ids, [self.link(i) for i in report["sections"]["prayer"]])  # type: ignore[index]
        first = self.written(self.ids[0])
        self.assertEqual(f"One for @{{member:{self.pia.id}}}", first.text)
        self.assertEqual([self.pia.id], [p.member_id for p in first.people])
        self.assertEqual(2, len(self.requests_of(report["id"])))

    def test_reordering_items_keeps_each_request_with_its_item(self) -> None:
        report = self.edited(
            self.meeting,
            prayer=[
                {**text("Two"), "prayerRequestId": self.ids[1]},
                {**text("One"), "prayerRequestId": self.ids[0]},
            ],
        )
        self.assertEqual([self.ids[1], self.ids[0]], [self.link(i) for i in report["sections"]["prayer"]])  # type: ignore[index]
        self.assertEqual("One", self.written(self.ids[0]).text)

    def test_an_older_client_with_no_ids_makes_no_duplicates(self) -> None:
        report = self.edited(self.meeting, prayer=[text("One"), text("Two")])
        self.assertEqual(self.ids, [self.link(i) for i in report["sections"]["prayer"]])  # type: ignore[index]
        self.assertEqual(2, len(self.all_requests()))

    def test_a_new_item_makes_a_new_request(self) -> None:
        report = self.edited(self.meeting, prayer=[*self.prayer(self.meeting), text("Three")])
        requests = self.requests_of(report["id"])
        self.assertEqual(["One", "Two", "Three"], [r.text for r in requests])
        self.assertEqual("user-lena", requests[2].author_user_id)

    def test_moving_the_meeting_moves_its_requests_asked_on_date(self) -> None:
        report = self.edited(
            self.meeting, meeting_date="2026-11-26", prayer=[{**text("One"), "prayerRequestId": self.ids[0]}]
        )
        self.assertEqual("2026-11-26", report["meetingDate"])
        self.assertEqual(date(2026, 11, 26), self.written(self.ids[0]).requested_on)
        # An item without its id is matched by text and follows too.
        self.edited(report, meeting_date="2026-11-19", prayer=[text("One")])
        self.assertEqual(date(2026, 11, 19), self.written(self.ids[0]).requested_on)

    def test_an_answered_request_keeps_its_date_when_the_meeting_moves_past_the_answer(self) -> None:
        self.client.post(
            f"/prayer-requests/{self.ids[0]}/status",
            json={"status": "answered", "answerKind": "asAsked", "answer": "Yes", "answeredOn": "2026-12-04"},
        )
        keep = [
            {**text("One"), "prayerRequestId": self.ids[0]},
            {**text("Two"), "prayerRequestId": self.ids[1]},
        ]
        self.edited(self.meeting, meeting_date="2026-12-08", prayer=keep)
        self.assertEqual(date(2026, 12, 3), self.written(self.ids[0]).requested_on)  # answered on the 4th
        self.assertEqual(date(2026, 12, 8), self.written(self.ids[1]).requested_on)

    def test_a_request_added_by_someone_elses_edit_is_authored_by_the_submitter(self) -> None:
        self.as_(self.elder, ELDER)
        report = self.edited(self.meeting, prayer=[*self.prayer(self.meeting), text("Three")])
        added = self.requests_of(report["id"])[2]
        self.assertEqual((self.lena.id, "user-lena"), (added.author_member_id, added.author_user_id))
        # The event names who made the edit.
        self.db.expire_all()
        created = self.db.scalars(
            select(PrayerRequestUpdate).where(PrayerRequestUpdate.prayer_request_id == added.id)
        ).one()
        self.assertEqual(self.elder.id, created.author_member_id)

    def test_a_removed_untouched_item_deletes_its_request(self) -> None:
        report = self.edited(self.meeting, prayer=[{**text("One"), "prayerRequestId": self.ids[0]}])
        self.assertEqual([self.ids[0]], [r.id for r in self.all_requests()])
        self.assertEqual([self.ids[0]], [self.link(i) for i in report["sections"]["prayer"]])  # type: ignore[index]

    def test_a_removed_touched_item_unlinks_its_request_and_keeps_it(self) -> None:
        self.client.post(f"/prayer-requests/{self.ids[1]}/updates", json={"text": "Moved"})
        self.edited(self.meeting, prayer=[{**text("One"), "prayerRequestId": self.ids[0]}])
        kept = self.written(self.ids[1])
        self.assertIsNone(kept.source_report_id)
        self.assertTrue(kept.unlinked_from_report)
        self.assertEqual(["created", "note", "unlinked"], self.events_of(kept.id))
        # It is a request of its own now: its text is edited on it, and it can be deleted.
        detail = self.client.get(f"/prayer-requests/{kept.id}").json()
        self.assertTrue(detail["unlinkedFromReport"])
        self.assertIsNone(detail["source"])
        patched = self.client.patch(
            f"/prayer-requests/{kept.id}", json={"segments": [{"type": "text", "text": "Two, renamed"}]}
        )
        self.assertEqual(200, patched.status_code, patched.text)
        self.assertEqual(204, self.client.delete(f"/prayer-requests/{kept.id}").status_code)

    def test_each_kind_of_touch_keeps_the_request(self) -> None:
        # Status, *Still praying*, visibility and Others each count (rule 9).
        self.client.post(f"/prayer-requests/{self.ids[0]}/status", json={"status": "closed"})
        self.client.patch(f"/prayer-requests/{self.ids[1]}", json={"others": "a neighbour"})
        self.edited(self.meeting, prayer=[])
        self.assertEqual(self.ids, [r.id for r in self.all_requests()])
        self.assertTrue(all(r.unlinked_from_report for r in self.all_requests()))

    def test_a_visibility_change_alone_keeps_the_request(self) -> None:
        self.client.patch(f"/prayer-requests/{self.ids[0]}", json={"visibility": "private"})
        self.edited(self.meeting, prayer=[{**text("Two"), "prayerRequestId": self.ids[1]}])
        self.assertEqual(self.ids, [r.id for r in self.all_requests()])

    def test_still_praying_alone_keeps_the_request(self) -> None:
        later = self.filed(meeting_date="2026-11-26", prayer=[text("Other")])
        self.client.post(f"/prayer-requests/{self.ids[0]}/prayed", json={"reportId": later["id"]})
        self.edited(self.meeting, prayer=[{**text("Two"), "prayerRequestId": self.ids[1]}])
        self.assertIn(self.ids[0], [r.id for r in self.all_requests()])

    def test_the_requests_edit_in_the_report_rule(self) -> None:
        response = self.client.patch(
            f"/prayer-requests/{self.ids[0]}", json={"segments": [{"type": "text", "text": "Nope"}]}
        )
        self.assertEqual(409, response.status_code)
        self.assertEqual("report", response.json()["code"])
        # A report's request is removed through the report, never directly (rule 20).
        self.assertEqual(409, self.client.delete(f"/prayer-requests/{self.ids[0]}").status_code)
        detail = self.client.get(f"/prayer-requests/{self.ids[0]}").json()
        self.assertEqual({"reportId": self.meeting["id"], "meetingDate": MEETING}, detail["source"])
        self.assertTrue(detail["editInReport"])
        self.as_(self.elder, {"prayerRequest": ["all", "view", "update"], "smallGroups": ["all", "view"]})
        self.assertIsNone(self.client.get(f"/prayer-requests/{self.ids[0]}").json()["source"])

    def test_deleting_the_report_deletes_untouched_requests_and_unlinks_the_rest(self) -> None:
        self.client.post(f"/prayer-requests/{self.ids[1]}/updates", json={"text": "Moved"})
        self.as_(self.elder, ELDER)
        self.assertEqual(204, self.client.delete(f"/small-group-reports/{self.meeting['id']}").status_code)
        left = self.all_requests()
        self.assertEqual([self.ids[1]], [r.id for r in left])
        self.assertIsNone(left[0].source_report_id)
        self.assertTrue(left[0].unlinked_from_report)
        self.assertEqual("unlinked", self.events_of(left[0].id)[-1])


class LinkErrorsTest(ReportRoutesTestCase):
    def test_a_prayer_item_may_only_carry_a_request_of_this_report(self) -> None:
        other = self.request(self.lena, group=self.g1)
        response = self.file(prayer=[{**text("One"), "prayerRequestId": other.id}])
        self.assertEqual(422, response.status_code, response.text)
        self.assertEqual("prayer_request", response.json()["code"])
        self.assertIn("prayer_request", response.json()["detail"])
        report = self.filed(prayer=[text("One")], meeting_date="2026-11-26")
        response = self.edit(report, prayer=[{**text("One"), "prayerRequestId": other.id}])
        self.assertEqual(422, response.status_code)
        self.assertEqual("prayer_request", response.json()["code"])

    def test_two_prayer_items_cannot_share_a_request(self) -> None:
        report = self.filed(prayer=[text("One")])
        request_id = self.link(report["sections"]["prayer"][0])  # type: ignore[index]
        response = self.edit(
            report,
            prayer=[
                {**text("One"), "prayerRequestId": request_id},
                {**text("Two"), "prayerRequestId": request_id},
            ],
        )
        self.assertEqual(422, response.status_code)

    def test_a_draft_has_no_requests_to_link(self) -> None:
        other = self.request(self.lena, group=self.g1)
        response = self.file(prayer=[{**text("One"), "prayerRequestId": other.id}], status="draft")
        self.assertEqual(422, response.status_code)

    def test_a_praise_item_links_to_a_request_of_the_reports_group(self) -> None:
        answered = self.request(self.lena, group=self.g1, status=PrayerStatus.ANSWERED)
        report = self.filed(praise=[{**text("It healed"), "prayerRequestId": answered.id}])
        item = report["sections"]["praise"][0]  # type: ignore[index]
        self.assertEqual(answered.id, self.link(item))
        self.assertEqual("answered", item["prayerRequest"]["status"])
        self.assertEqual("asAsked", item["prayerRequest"]["answerKind"])
        # It only links: neither text changes, and no request is created from praise.
        self.assertEqual("For healing", self.written(answered.id).text)
        self.assertEqual(1, len(self.all_requests()))

    def test_a_praise_item_cannot_link_to_another_groups_request_or_a_missing_one(self) -> None:
        elsewhere = self.request(self.luis, group=self.g2)
        church = self.request(self.luis)
        for request_id in (elsewhere.id, church.id, 999999):
            response = self.file(praise=[{**text("Thanks"), "prayerRequestId": request_id}])
            self.assertEqual(422, response.status_code, request_id)
            self.assertEqual("prayer_request", response.json()["code"])

    def test_a_follow_up_item_cannot_link(self) -> None:
        mine = self.request(self.lena, group=self.g1)
        response = self.file(follow_up=[{**text("Visit"), "prayerRequestId": mine.id}])
        self.assertEqual(422, response.status_code)

    def test_deleting_the_linked_request_clears_the_praise_link(self) -> None:
        mine = self.request(self.lena, group=self.g1)
        report = self.filed(praise=[{**text("Thanks"), "prayerRequestId": mine.id}])
        self.db.delete(mine)
        self.db.flush()
        self.db.expire_all()
        items = list(
            self.db.scalars(
                select(SmallGroupReportItem).where(SmallGroupReportItem.report_id == report["id"])
            )
        )
        self.assertIsNone(items[0].prayer_request_id)


class ReadingTest(ReportRoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.meeting = self.filed(prayer=[text("One")])
        self.request_id = self.link(self.meeting["sections"]["prayer"][0])  # type: ignore[index]

    def item(self) -> dict[str, Any]:
        response = self.client.get(f"/small-group-reports/{self.meeting['id']}")
        self.assertEqual(200, response.status_code, response.text)
        return response.json()["sections"]["prayer"][0]

    def test_an_editor_who_sees_the_request_gets_the_pill_and_the_id(self) -> None:
        item = self.item()
        self.assertEqual(self.request_id, self.link(item))
        self.assertEqual("praying", item["prayerRequest"]["status"])  # type: ignore[index]

    def test_a_viewer_who_cannot_see_the_request_gets_no_pill(self) -> None:
        self.as_(self.elder, {"smallGroupReports": ["view"], "smallGroups": ["all", "view"]})
        item = self.item()
        self.assertIsNone(item["prayerRequest"])
        self.assertIsNone(self.link(item))  # not an editor: the raw link isn't sent either

    def test_an_editor_who_cannot_see_it_still_gets_the_id_to_send_back(self) -> None:
        self.as_(
            self.elder,
            {"smallGroupReports": ["view", "update"], "smallGroups": ["all", "view"], "prayerRequest": []},
        )
        item = self.item()
        self.assertIsNone(item["prayerRequest"])
        self.assertEqual(self.request_id, self.link(item))

    def test_someone_who_may_view_reports_but_not_this_request_sees_no_pill(self) -> None:
        private = self.written(self.request_id)
        private.visibility = PrayerVisibility.PRIVATE
        private.author_user_id = "someone-else"
        self.db.flush()
        self.assertIsNone(self.item()["prayerRequest"])

    def test_the_shared_endpoint_carries_the_pill_but_never_the_id(self) -> None:
        response = self.client.get(f"/small-group-reports/shared?date={MEETING}")
        self.assertEqual(200, response.status_code, response.text)
        entry = next(e for e in response.json()["entries"] if e["reportId"] == self.meeting["id"])
        item = entry["sections"]["prayer"][0]
        self.assertEqual(self.request_id, item["prayerRequest"]["id"])
        self.assertIsNone(item["prayerRequestId"])
        self.as_(self.elder, {"smallGroupReports": ["view"], "smallGroups": ["all", "view"]})
        entry = next(
            e
            for e in self.client.get(f"/small-group-reports/shared?date={MEETING}").json()["entries"]
            if e["reportId"] == self.meeting["id"]
        )
        self.assertIsNone(entry["sections"]["prayer"][0]["prayerRequest"])

    def test_the_status_pill_follows_the_request(self) -> None:
        self.client.post(
            f"/prayer-requests/{self.request_id}/status",
            json={"status": "answered", "answerKind": "differently", "answer": "Another way"},
        )
        pill = self.item()["prayerRequest"]
        self.assertEqual({"id": self.request_id, "status": "answered", "answerKind": "differently"}, pill)

    def test_the_answered_flow_adds_a_praise_item_linked_to_the_request(self) -> None:
        self.client.post(
            f"/prayer-requests/{self.request_id}/status",
            json={"status": "answered", "answerKind": "asAsked", "answer": "It healed"},
        )
        report = self.client.get(f"/small-group-reports/{self.meeting['id']}").json()
        edited = self.edited(
            report,
            prayer=[{**text("One"), "prayerRequestId": self.request_id}],
            praise=[{**text("It healed"), "prayerRequestId": self.request_id}],
        )
        self.assertEqual(self.request_id, self.link(edited["sections"]["praise"][0]))  # type: ignore[index]
        self.assertEqual(1, len(self.all_requests()))
        self.assertNotIn("unlinked", self.events_of(self.request_id))
        self.assertEqual(
            [PrayerUpdateKind.CREATED.value, PrayerUpdateKind.STATUS_CHANGED.value],
            self.events_of(self.request_id),
        )
