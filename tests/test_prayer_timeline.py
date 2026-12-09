"""Prayer requests, stage 5: the person timeline's `prayerRequest` kind (rule 27)."""

from __future__ import annotations

from datetime import date
from typing import Any

from prayer_support import ELDER, LEADER, NOTHING, PrayerRoutesTestCase
from test_prayer_reports import ReportRoutesTestCase, text

from membership_management.data.prayer.models import PrayerStatus, PrayerVisibility

RANGE = "from=2026-06-01"


class PrayerTimelineTest(PrayerRoutesTestCase):
    def timeline(self, query: str = RANGE) -> dict[str, Any]:
        response = self.client.get(f"/members/{self.pia.id}/timeline?{query}")
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def prayer_entries(self, query: str = RANGE) -> list[dict[str, Any]]:
        return [e for e in self.timeline(query)["entries"] if e["kind"] == "prayerRequest"]

    def test_a_request_without_a_report_that_tags_the_person_gets_a_requested_row(self) -> None:
        asked = self.request(self.lena, group=self.g1, tagged=[self.pia], requested_on=date(2026, 11, 1))
        timeline = self.timeline()
        entry = next(e for e in timeline["entries"] if e["kind"] == "prayerRequest")
        self.assertEqual("requested", entry["event"])
        self.assertEqual("2026-11-01", entry["date"])
        self.assertEqual(asked.id, entry["prayerRequest"]["id"])
        self.assertEqual("praying", entry["prayerRequest"]["status"])
        self.assertEqual(1, timeline["counts"]["prayer"])

    def test_an_answered_request_gets_a_second_row_on_its_answered_date(self) -> None:
        self.request(
            self.lena,
            group=self.g1,
            tagged=[self.pia],
            status=PrayerStatus.ANSWERED,
            requested_on=date(2026, 10, 1),
            answered_on=date(2026, 12, 1),
        )
        entries = self.prayer_entries()
        self.assertEqual(["answered", "requested"], [e["event"] for e in entries])
        self.assertEqual(["2026-12-01", "2026-10-01"], [e["date"] for e in entries])
        self.assertEqual("It healed", entries[0]["prayerRequest"]["answer"])
        self.assertEqual(2, self.timeline()["counts"]["prayer"])

    def test_a_report_request_shows_only_when_answered(self) -> None:
        meeting = self.report(self.g1)
        asked = self.request(self.lena, group=self.g1, tagged=[self.pia])
        answered = self.request(self.lena, group=self.g1, tagged=[self.pia], status=PrayerStatus.ANSWERED)
        asked.source_report_id = meeting.id
        answered.source_report_id = meeting.id
        self.db.flush()
        entries = self.prayer_entries()
        self.assertEqual(
            [("answered", answered.id)], [(e["event"], e["prayerRequest"]["id"]) for e in entries]
        )

    def test_a_request_that_does_not_tag_the_person_is_not_listed(self) -> None:
        self.request(self.lena, group=self.g1, tagged=[self.lena])
        self.assertEqual([], self.prayer_entries())

    def test_only_requests_the_caller_can_open(self) -> None:
        self.request(self.elder, tagged=[self.pia], visibility=PrayerVisibility.PRIVATE)
        self.request(self.elder, group=self.g2, tagged=[self.pia], visibility=PrayerVisibility.GROUP)
        mine = self.request(self.lena, group=self.g1, tagged=[self.pia])
        self.as_(self.lena, LEADER)
        self.assertEqual([mine.id], [e["prayerRequest"]["id"] for e in self.prayer_entries()])
        self.as_(self.elder, ELDER)
        self.assertEqual(3, len(self.prayer_entries()))
        self.as_(self.lena, {**LEADER, "prayerRequest": []})
        self.assertEqual([], self.prayer_entries())
        self.as_(self.lena, {k: v for k, v in LEADER.items() if k != "prayerRequest"} | NOTHING)
        self.assertEqual([], self.prayer_entries())

    def test_the_range_and_latest_apply_to_each_rows_date(self) -> None:
        self.request(self.lena, group=self.g1, tagged=[self.pia], requested_on=date(2026, 7, 1))
        self.request(self.lena, group=self.g1, tagged=[self.pia], requested_on=date(2026, 11, 1))
        self.assertEqual(
            ["2026-11-01"], [e["date"] for e in self.prayer_entries("from=2026-10-01&to=2026-12-01")]
        )
        timeline = self.timeline("from=2026-10-01&to=2026-12-01")
        self.assertEqual("2026-07-01", timeline["earliestDate"])
        self.assertEqual(["2026-11-01"], [e["date"] for e in self.prayer_entries("latest=1")])

    def test_picking_a_group_keeps_that_groups_requests_only(self) -> None:
        mine = self.request(self.lena, group=self.g1, tagged=[self.pia])
        self.request(self.elder, tagged=[self.pia])
        other = self.request(self.luis, group=self.g2, tagged=[self.pia])
        found = self.prayer_entries(f"{RANGE}&smallGroupId={self.g1.id}")
        self.assertEqual([mine.id], [e["prayerRequest"]["id"] for e in found])
        self.assertNotIn(other.id, [e["prayerRequest"]["id"] for e in found])

    def test_the_row_carries_the_same_shape_as_the_prayer_list(self) -> None:
        asked = self.request(self.lena, group=self.g1, tagged=[self.pia])
        row = self.prayer_entries()[0]["prayerRequest"]
        listed = next(
            i for i in self.client.get("/prayer-requests?tab=all").json()["items"] if i["id"] == asked.id
        )
        self.assertEqual(listed, row)


class TimelineReportPillTest(ReportRoutesTestCase):
    def test_a_report_rows_prayer_item_carries_the_requests_pill(self) -> None:
        tagged = {
            "segments": [
                {"type": "text", "text": "For "},
                {"type": "person", "person": {"type": "member", "id": self.pia.id}},
            ]
        }
        report = self.filed(prayer=[tagged], praise=[text("Thanks")])
        request_id = self.link(report["sections"]["prayer"][0])
        response = self.client.get(f"/members/{self.pia.id}/timeline?from=2026-06-01")
        self.assertEqual(200, response.status_code, response.text)
        entries = response.json()["entries"]
        # The report's request shows as its item in the report row, not as a row of its own.
        self.assertEqual([], [e for e in entries if e["kind"] == "prayerRequest"])
        item = next(e for e in entries if e["kind"] == "report")["report"]["items"][0]
        self.assertEqual({"id": request_id, "status": "praying", "answerKind": None}, item["prayerRequest"])
        self.as_(self.elder, {"members": ["all", "view"], "smallGroups": ["all", "view"]})
        response = self.client.get(f"/members/{self.pia.id}/timeline?from=2026-06-01")
        item = next(e for e in response.json()["entries"] if e["kind"] == "report")["report"]["items"][0]
        self.assertIsNone(item["prayerRequest"])
