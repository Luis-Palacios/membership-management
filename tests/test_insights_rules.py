"""The reasons to check on someone (insights spec rules 5-9, 15), on plain values: no database."""

from __future__ import annotations

import unittest
from datetime import date, timedelta
from typing import TYPE_CHECKING

from membership_management.data.insights.results import CareEvidenceRow, Mark, Reason
from membership_management.data.insights.rules import (
    missed_run,
    no_church_run,
    reason_sort_key,
    reasons_for,
    unbroken_start,
)
from membership_management.data.insights.services import _checked_on
from membership_management.data.small_groups.services import church_sunday

if TYPE_CHECKING:
    from membership_management.data.small_groups.results import PersonKey

TODAY = date(2026, 12, 4)  # a Friday


def marks(*rows: tuple[bool | None, bool | None], weekly_from: date = date(2026, 12, 1)) -> list[Mark]:
    """One person's rows, newest first, a meeting a week going back from `weekly_from` (a Tuesday)."""
    return [
        Mark(
            report_id=100 - i,
            meeting_date=weekly_from - timedelta(weeks=i),
            rank=i + 1,
            attended_group=group,
            attended_church=church,
            has_observation=False,
        )
        for i, (group, church) in enumerate(rows)
    ]


def reasons(
    rows: list[Mark],
    *,
    joined: date = date(2026, 1, 1),
    touch: date | None = None,
    last_attended: date | None = None,
) -> list[Reason]:
    return reasons_for(
        group_id=1,
        joined_at=joined,
        marks=rows,
        last_touch_on=touch,
        last_attended_on=last_attended,
        today=TODAY,
        sunday_of=church_sunday,
    )


def kinds(found: list[Reason]) -> list[str]:
    return [r.kind for r in found]


class UnbrokenStartTest(unittest.TestCase):
    def test_a_role_change_is_the_same_stay(self) -> None:
        # Co-leader for 3 years until 10 days ago, then a plain member: the stay began 3 years ago.
        ended = [(date(2023, 12, 1), TODAY - timedelta(days=10))]
        self.assertEqual(date(2023, 12, 1), unbroken_start(TODAY - timedelta(days=10), ended))

    def test_several_role_changes_chain(self) -> None:
        ended = [(date(2025, 6, 1), date(2026, 1, 1)), (date(2024, 1, 1), date(2025, 6, 1))]
        self.assertEqual(date(2024, 1, 1), unbroken_start(date(2026, 1, 1), ended))

    def test_a_same_day_role_change_and_back_keeps_the_stay(self) -> None:
        # Member since 2024, made co-leader and set back the same day 10 days ago: still the 2024 stay.
        changed = TODAY - timedelta(days=10)
        ended = [(date(2024, 1, 1), changed), (changed, changed)]
        self.assertEqual(date(2024, 1, 1), unbroken_start(changed, ended))

    def test_a_gap_is_a_new_join(self) -> None:
        ended = [(date(2025, 1, 1), date(2025, 6, 1))]
        self.assertEqual(date(2026, 1, 1), unbroken_start(date(2026, 1, 1), ended))
        self.assertEqual(date(2026, 1, 1), unbroken_start(date(2026, 1, 1), []))

    def test_such_a_person_is_not_new_and_can_be_quiet(self) -> None:
        start = unbroken_start(TODAY - timedelta(days=10), [(date(2023, 12, 1), TODAY - timedelta(days=10))])
        found = reasons(marks((True, True), (True, True)), joined=start)
        self.assertEqual(["quiet"], kinds(found))


class MissedMeetingsTest(unittest.TestCase):
    def test_three_in_a_row_is_listed_with_the_latest_miss(self) -> None:
        found = reasons(
            marks((False, True), (False, True), (False, True), (True, True)), last_attended=date(2026, 11, 10)
        )
        self.assertEqual(["missedMeetings"], kinds(found))
        self.assertEqual(3, found[0].count)
        self.assertEqual(date(2026, 12, 1), found[0].latest_missed)
        self.assertEqual(date(2026, 11, 10), found[0].last_attended)

    def test_two_is_not_enough_and_attending_ends_the_run(self) -> None:
        self.assertEqual([], reasons(marks((False, True), (False, True), (True, True)), touch=TODAY))
        self.assertEqual(
            [], reasons(marks((True, True), (False, True), (False, True), (False, True)), touch=TODAY)
        )

    def test_never_came_since_joining(self) -> None:
        found = reasons(
            marks((False, True), (False, True), (False, True)),
            joined=date(2026, 11, 1),
            last_attended=date(2026, 6, 1),
        )
        self.assertIsNone(found[0].last_attended)

    def test_the_run_is_the_same_count_as_reports_rule_11(self) -> None:
        run = missed_run(marks((False, None), (False, None), (None, None), (True, True), (False, True)))
        # null counts as not attended, like missed_streaks_by_person
        self.assertEqual(3, run.count if run else None)
        self.assertIsNone(missed_run(marks((True, True), (False, True))))


class NoChurchTest(unittest.TestCase):
    def test_four_sundays_without_church_while_coming_to_the_group(self) -> None:
        rows = marks((True, False), (True, False), (True, False), (True, False), (True, True))
        found = reasons(rows, touch=TODAY)
        self.assertEqual(["noChurch"], kinds(found))
        # With nothing noted for 60 days the same person is also quiet, listed after it (rule 9).
        self.assertEqual(["noChurch", "quiet"], kinds(reasons(rows)))
        self.assertEqual(4, found[0].sundays)

    def test_a_missed_streak_says_more(self) -> None:
        found = reasons(marks((False, False), (False, False), (False, False), (False, False)))
        self.assertEqual(["missedMeetings"], kinds(found))

    def test_null_neither_breaks_nor_extends_and_one_sunday_at_church_ends_it(self) -> None:
        self.assertIsNone(
            no_church_run(marks((True, False), (True, None), (True, False), (True, False)), church_sunday)
        )
        self.assertIsNotNone(
            no_church_run(
                marks((True, False), (True, None), (True, False), (True, False), (True, False)), church_sunday
            )
        )
        self.assertIsNone(
            no_church_run(
                marks((True, False), (True, False), (True, True), (True, False), (True, False)), church_sunday
            )
        )

    def test_two_reports_of_one_church_week_are_one_sunday(self) -> None:
        tuesday, friday = date(2026, 11, 24), date(2026, 11, 27)
        rows = [Mark(1, friday, 1, True, False, False), Mark(2, tuesday, 2, True, False, False)]
        self.assertIsNone(no_church_run(rows, church_sunday))  # one Sunday, not two


class NewTest(unittest.TestCase):
    def test_new_between_day_7_and_30_with_nothing_noted(self) -> None:
        self.assertEqual(["new"], kinds(reasons([], joined=TODAY - timedelta(days=10))))
        self.assertEqual(["new"], kinds(reasons([], joined=TODAY - timedelta(days=7))))
        self.assertEqual(["new"], kinds(reasons([], joined=TODAY - timedelta(days=30))))
        self.assertEqual([], reasons([], joined=TODAY - timedelta(days=6)))
        self.assertEqual([], reasons([], joined=TODAY - timedelta(days=31)))

    def test_any_touch_since_joining_clears_it(self) -> None:
        joined = TODAY - timedelta(days=10)
        self.assertEqual([], reasons([], joined=joined, touch=joined))
        self.assertEqual(["new"], kinds(reasons([], joined=joined, touch=joined - timedelta(days=1))))


class QuietTest(unittest.TestCase):
    coming = (
        (True, True),
        (True, True),
        (True, True),
        (True, True),
    )

    def test_quiet_when_coming_and_nothing_noted_for_60_days(self) -> None:
        found = reasons(marks(*self.coming), touch=TODAY - timedelta(days=74))
        self.assertEqual(["quiet"], kinds(found))
        self.assertEqual(74, found[0].days_since_touch)

    def test_never_noted_has_no_days(self) -> None:
        found = reasons(marks(*self.coming))
        self.assertEqual(["quiet"], kinds(found))
        self.assertIsNone(found[0].days_since_touch)

    def test_a_recent_touch_or_not_coming_or_still_new_is_not_quiet(self) -> None:
        self.assertEqual([], reasons(marks(*self.coming), touch=TODAY - timedelta(days=59)))
        self.assertEqual([], reasons(marks((False, True), (False, True)), touch=TODAY - timedelta(days=90)))
        # Attended only a report older than the last 4: not "coming" (and a streak of 4 is its own reason).
        found = reasons(
            marks((False, True), (False, True), (False, True), (False, True), (True, True)), touch=TODAY
        )
        self.assertEqual(["missedMeetings"], kinds(found))
        self.assertEqual(["new"], kinds(reasons(marks(*self.coming), joined=TODAY - timedelta(days=20))))


class OrderTest(unittest.TestCase):
    def test_reason_kinds_then_their_own_order(self) -> None:
        missed_more = Reason("missedMeetings", 1, count=5)
        missed_less = Reason("missedMeetings", 1, count=3)
        church = Reason("noChurch", 1, sundays=4)
        older_join = Reason("new", 1, joined_at=date(2026, 11, 5))
        newer_join = Reason("new", 1, joined_at=date(2026, 11, 20))
        never = Reason("quiet", 1, days_since_touch=None)
        long_ago = Reason("quiet", 1, days_since_touch=90)
        ordered = [missed_more, missed_less, church, older_join, newer_join, never, long_ago]
        shuffled = [ordered[i] for i in (6, 2, 4, 0, 5, 3, 1)]
        self.assertEqual(ordered, sorted(shuffled, key=reason_sort_key))


class CheckedOnTest(unittest.TestCase):
    person: PersonKey = ("member", 7)

    def missed(self) -> Reason:
        return Reason(
            "missedMeetings",
            1,
            count=3,
            latest_missed=date(2026, 12, 1),
            latest_report_id=100,
            check_from=date(2026, 12, 1),
        )

    def entry(self, on: date) -> CareEvidenceRow:
        return CareEvidenceRow(7, None, 812, on, "call", "Ana Morales")

    def test_an_entry_on_or_after_the_latest_miss_answers_it(self) -> None:
        got = _checked_on([self.missed()], self.person, [self.entry(date(2026, 12, 1))], {}, None)
        if got is None:
            self.fail("expected checked on")
        self.assertEqual(
            ("careLog", 812, "call", "Ana Morales"), (got.via, got.entry_id, got.kind, got.by_name)
        )

    def test_an_entry_before_the_latest_miss_does_not(self) -> None:
        self.assertIsNone(
            _checked_on([self.missed()], self.person, [self.entry(date(2026, 11, 30))], {}, None)
        )

    def test_an_observation_on_the_latest_miss_answers_it_inside_the_audience(self) -> None:
        noted = {(1, self.person): [Mark(100, date(2026, 12, 1), 1, False, True, True)]}
        got = _checked_on([self.missed()], self.person, [], noted, None)
        if got is None:
            self.fail("expected checked on")
        self.assertEqual(("observation", 100), (got.via, got.report_id))
        self.assertIsNone(_checked_on([self.missed()], self.person, [], noted, frozenset({2})))

    def test_new_and_quiet_are_never_checked_on(self) -> None:
        reasons_ = [self.missed(), Reason("quiet", 2, days_since_touch=70)]
        self.assertIsNone(_checked_on(reasons_, self.person, [self.entry(date(2026, 12, 2))], {}, None))


if __name__ == "__main__":
    unittest.main()
