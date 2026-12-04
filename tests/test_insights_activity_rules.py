"""The leader activity numbers on plain values (insights spec, Part 2, rules 22, 24, 25): no database."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

from membership_management.data.insights.activity_results import ElderCommentRow, ReportNumbers, ReportStatRow
from membership_management.data.insights.activity_rules import conversation_numbers, period, report_numbers
from membership_management.data.small_groups.results import RecentMeeting
from membership_management.data.small_groups.services import church_sunday

TODAY = date(2026, 12, 4)


def stat(
    report_id: int,
    meeting: date,
    *,
    held: bool = True,
    days: int | None = 1,
    week: int | None = None,
    observations: int = 0,
    items: int = 0,
) -> ReportStatRow:
    return ReportStatRow(
        report_id,
        meeting,
        held,
        week,
        None if days is None else meeting + timedelta(days=days),
        observations,
        items,
    )


def numbers(
    meetings: list[RecentMeeting], stats: list[ReportStatRow], weeks_off: frozenset[date] = frozenset()
) -> ReportNumbers:
    return report_numbers(meetings, {s.report_id: s for s in stats}, weeks_off, church_sunday)


class PeriodTest(unittest.TestCase):
    def test_ends_yesterday_and_covers_whole_weeks(self) -> None:
        self.assertEqual((date(2026, 10, 9), date(2026, 12, 3)), period(TODAY, 8))
        first, last = period(TODAY, 26)
        self.assertEqual(26 * 7, (last - first).days + 1)
        self.assertEqual(date(2026, 12, 3), last)


class ReportNumbersTest(unittest.TestCase):
    def test_expected_filed_not_held_and_not_filed(self) -> None:
        meetings = [
            RecentMeeting(date(2026, 12, 1), 1, True),
            RecentMeeting(date(2026, 11, 24), 2, False),
            RecentMeeting(date(2026, 11, 17), None),
            RecentMeeting(date(2026, 11, 10), 4, True),
        ]
        result = numbers(
            meetings,
            [
                stat(1, date(2026, 12, 1), days=1),
                stat(2, date(2026, 11, 24), held=False, days=3),
                stat(4, date(2026, 11, 10), days=0),
            ],
        )
        self.assertEqual((4, 2, 1, 1), (result.expected, result.filed, result.not_held, result.not_filed))

    def test_a_church_wide_no_meeting_is_left_out_of_expected(self) -> None:
        # The week of Nov 22 is a church-wide no meeting: its report is linked to the week.
        meetings = [
            RecentMeeting(date(2026, 12, 1), 1, True),
            RecentMeeting(date(2026, 11, 24), 2, False),
            RecentMeeting(date(2026, 11, 17), 3, True),
        ]
        result = numbers(
            meetings,
            [
                stat(1, date(2026, 12, 1)),
                stat(2, date(2026, 11, 24), held=False, week=7),
                stat(3, date(2026, 11, 17)),
            ],
        )
        self.assertEqual((2, 2, 0, 0), (result.expected, result.filed, result.not_held, result.not_filed))

    def test_a_group_with_no_report_in_a_church_wide_week_is_not_expected(self) -> None:
        meetings = [RecentMeeting(date(2026, 11, 24), None), RecentMeeting(date(2026, 11, 17), None)]
        result = numbers(meetings, [], frozenset({date(2026, 11, 22)}))
        self.assertEqual((1, 1), (result.expected, result.not_filed))

    def test_a_leaders_own_no_meeting_in_a_church_wide_week_counts_as_not_held(self) -> None:
        # Editing the church-wide report unlinked it (`no_meeting_week_id` null): it is the leader's own.
        result = numbers(
            [RecentMeeting(date(2026, 11, 24), 2, False)],
            [stat(2, date(2026, 11, 24), held=False)],
            frozenset({date(2026, 11, 22)}),
        )
        self.assertEqual((1, 0, 1, 0), (result.expected, result.filed, result.not_held, result.not_filed))

    def test_median_days_and_the_share_within_two_days(self) -> None:
        meetings = [RecentMeeting(date(2026, 11, 3) + timedelta(weeks=i), i + 1, True) for i in range(4)]
        # 0, 1, 2 and 6 days after the meeting: median 1.5, three of four within 2 days.
        stats = [
            stat(i + 1, m.date, days=d) for i, (m, d) in enumerate(zip(meetings, (0, 1, 2, 6), strict=True))
        ]
        result = numbers(meetings, stats)
        self.assertEqual(1.5, result.median_days_to_submit)
        self.assertEqual(0.75, result.submitted_within_2_days_share)

    def test_not_held_reports_count_for_days_to_submit_too(self) -> None:
        result = numbers(
            [RecentMeeting(date(2026, 11, 24), 2, False)], [stat(2, date(2026, 11, 24), held=False, days=5)]
        )
        self.assertEqual(5, result.median_days_to_submit)
        self.assertEqual(0.0, result.submitted_within_2_days_share)

    def test_nothing_submitted_gives_null_numbers(self) -> None:
        result = numbers([RecentMeeting(date(2026, 11, 24), None)], [])
        self.assertIsNone(result.median_days_to_submit)
        self.assertIsNone(result.submitted_within_2_days_share)
        self.assertIsNone(result.observations_per_report)
        self.assertIsNone(result.items_per_report)

    def test_notes_per_report_average_held_reports_only(self) -> None:
        meetings = [
            RecentMeeting(date(2026, 12, 1), 1, True),
            RecentMeeting(date(2026, 11, 24), 2, True),
            RecentMeeting(date(2026, 11, 17), 3, False),
        ]
        result = numbers(
            meetings,
            [
                stat(1, date(2026, 12, 1), observations=2, items=4),
                stat(2, date(2026, 11, 24), observations=3, items=5),
                stat(3, date(2026, 11, 17), held=False),
            ],
        )
        self.assertEqual(2.5, result.observations_per_report)
        self.assertEqual(4.5, result.items_per_report)

    def test_observations_are_null_when_the_viewer_cannot_read_them(self) -> None:
        result = report_numbers(
            [RecentMeeting(date(2026, 12, 1), 1, True)],
            {1: stat(1, date(2026, 12, 1), observations=2, items=4)},
            frozenset(),
            church_sunday,
            observations_visible=False,
        )
        self.assertIsNone(result.observations_per_report)
        self.assertEqual(4.0, result.items_per_report)


class ConversationNumbersTest(unittest.TestCase):
    @staticmethod
    def at(hour: int) -> datetime:
        return datetime(2026, 11, 20, tzinfo=timezone.utc) + timedelta(hours=hour)

    def test_median_reply_hours_and_unanswered(self) -> None:
        result = conversation_numbers(
            [
                ElderCommentRow(1, self.at(0), self.at(10)),
                ElderCommentRow(1, self.at(0), self.at(30)),
                ElderCommentRow(1, self.at(5), None),
            ]
        )
        self.assertEqual(20.0, result.median_reply_hours)
        self.assertEqual(1, result.unanswered)

    def test_no_comments_gives_a_null_median(self) -> None:
        result = conversation_numbers([])
        self.assertIsNone(result.median_reply_hours)
        self.assertEqual(0, result.unanswered)

    def test_only_unanswered_comments_give_a_null_median(self) -> None:
        result = conversation_numbers([ElderCommentRow(1, self.at(0), None)])
        self.assertIsNone(result.median_reply_hours)
        self.assertEqual(1, result.unanswered)


if __name__ == "__main__":
    unittest.main()
