"""The leader activity numbers on plain values: no database (insights spec, Part 2, rules 22, 24, 25)."""

from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from statistics import median

from membership_management.data.insights.activity_results import (
    ConversationNumbers,
    ElderCommentRow,
    ReportNumbers,
    ReportStatRow,
)
from membership_management.data.small_groups.results import RecentMeeting

# Rule 22.
PERIOD_WEEKS = (4, 8, 12, 26)
DEFAULT_WEEKS = 8
# Rule 24: "submitted within 2 days" of the meeting.
SUBMITTED_SOON_DAYS = 2


def period(today: date, weeks: int) -> tuple[date, date]:
    """Rule 22: the last `weeks` whole weeks, ending yesterday (both days included)."""
    last = today - timedelta(days=1)
    return last - timedelta(days=weeks * 7 - 1), last


def _round(value: float, digits: int) -> float:
    return round(value, digits)


def _average(values: Sequence[int]) -> float | None:
    return _round(sum(values) / len(values), 1) if values else None


def report_numbers(
    meetings: Sequence[RecentMeeting],
    stats: Mapping[int, ReportStatRow],
    no_meeting_week_starts: frozenset[date],
    sunday_of: Callable[[date], date],
    *,
    observations_visible: bool = True,
) -> ReportNumbers:
    """Rule 24 for one group, from reports rule 10's meetings over the period (`recent_meetings`).

    A church-wide no meeting is left out of `expected` altogether: a report still linked to the week
    (`no_meeting_week_id`), or a meeting with no report in a week the church marked. A leader's own
    no meeting (including a church-wide one they edited, which unlinks it) counts as `notHeld`.
    """
    expected = filed = not_held = not_filed = 0
    days: list[int] = []
    observations: list[int] = []
    items: list[int] = []
    for meeting in meetings:
        if meeting.report_id is None:
            if sunday_of(meeting.date) in no_meeting_week_starts:
                continue
            expected += 1
            not_filed += 1
            continue
        stat = stats.get(meeting.report_id)
        if stat is None or stat.no_meeting_week_id is not None:
            continue
        expected += 1
        if stat.submitted_on is not None:
            days.append(max((stat.submitted_on - stat.meeting_date).days, 0))
        if stat.held:
            filed += 1
            observations.append(stat.observation_count)
            items.append(stat.item_count)
        else:
            not_held += 1
    return ReportNumbers(
        expected=expected,
        filed=filed,
        not_held=not_held,
        not_filed=not_filed,
        median_days_to_submit=_round(median(days), 1) if days else None,
        submitted_within_2_days_share=(
            _round(sum(1 for d in days if d <= SUBMITTED_SOON_DAYS) / len(days), 2) if days else None
        ),
        observations_per_report=_average(observations) if observations_visible else None,
        items_per_report=_average(items),
    )


def conversation_numbers(comments: Sequence[ElderCommentRow]) -> ConversationNumbers:
    """Rule 25: the median wait from an elder-side comment to the next leaders-side one in its thread, and
    how many elder comments have no such reply yet."""
    waits = [
        (c.replied_at - c.created_at).total_seconds() / 3600 for c in comments if c.replied_at is not None
    ]
    return ConversationNumbers(
        median_reply_hours=_round(median(waits), 1) if waits else None,
        unanswered=sum(1 for c in comments if c.replied_at is None),
    )
