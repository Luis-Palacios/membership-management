"""The reasons to check on someone (insights spec, rules 5-9), as pure functions: no database, no HTTP.

`services.py` loads the data the way the viewer may see it and calls these, so the rules can be tried
on plain values.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date

from membership_management.data.insights.results import Mark, Reason, ReasonKind

MISSED_MEETINGS_MIN = 3
NO_CHURCH_SUNDAYS = 4
NEW_IN_GROUP_DAYS = 30
NEW_GRACE_DAYS = 7
QUIET_DAYS = 60
# "Attended at least one of the group's last 4 held reports" (rule 8).
QUIET_RECENT_REPORTS = 4

# Rule 9: the order of reasons; the first is the row's main one.
REASON_ORDER: tuple[ReasonKind, ...] = ("missedMeetings", "noChurch", "new", "quiet")
# The reasons *Checked on* can answer (rule 10); `new` and `quiet` go away with any touch instead.
CHECKABLE: frozenset[ReasonKind] = frozenset({"missedMeetings", "noChurch"})


@dataclass(frozen=True)
class MissedRun:
    count: int
    latest: Mark


@dataclass(frozen=True)
class NoChurchRun:
    sundays: int
    latest_sunday: date
    latest: Mark


def unbroken_start(joined_at: date, ended: Sequence[tuple[date, date]]) -> date:
    """When this person's unbroken time in the group began. A role change closes a period and opens the next
    on the same day, so a period that ended on the day this one began is the same stay: walk back through
    them. `ended` is the person's closed `(joined_at, left_at)` periods in this group, any role. Leaving and
    coming back later is a new join."""
    start = joined_at
    # Newest first, so when two periods ended the same day (a same-day role change and back) the earliest
    # `joined_at` is the one kept and the chain still walks back past it.
    by_end = {left: joined for joined, left in sorted(ended, reverse=True)}
    while start in by_end and by_end[start] < start:
        start = by_end[start]
    return start


def missed_run(marks: Sequence[Mark]) -> MissedRun | None:
    """Reports rule 11 (the same count as `missed_streaks_by_person`): the leading run of
    `attended_group` not true, newest report first, with the newest report of it. `marks` is one
    person's rows, newest first; reports where they have no row are simply absent."""
    count = 0
    latest: Mark | None = None
    for mark in marks:
        if mark.attended_group:
            break
        count += 1
        latest = latest or mark
    return MissedRun(count, latest) if latest is not None else None


def no_church_run(marks: Sequence[Mark], sunday_of: Callable[[date], date]) -> NoChurchRun | None:
    """Rule 6: the run of church Sundays, newest first, on which they didn't attend church. Reports are
    deduplicated by church Sunday (reports rule 12); a Sunday with any `attended_church = true` ends the
    run, and rows with `attended_church` null neither break nor extend it. At least `NO_CHURCH_SUNDAYS`."""
    by_sunday: dict[date, list[Mark]] = {}
    for mark in marks:
        by_sunday.setdefault(sunday_of(mark.meeting_date), []).append(mark)
    run = 0
    latest_sunday: date | None = None
    latest: Mark | None = None
    for sunday, sunday_marks in by_sunday.items():
        answers = [m for m in sunday_marks if m.attended_church is not None]
        if not answers:
            continue
        if any(m.attended_church for m in answers):
            break
        run += 1
        if latest is None:
            latest_sunday, latest = sunday, answers[0]
    if run < NO_CHURCH_SUNDAYS or latest is None or latest_sunday is None:
        return None
    return NoChurchRun(run, latest_sunday, latest)


def reasons_for(
    *,
    group_id: int,
    joined_at: date,
    marks: Sequence[Mark],
    last_touch_on: date | None,
    last_attended_on: date | None,
    today: date,
    sunday_of: Callable[[date], date],
) -> list[Reason]:
    """The reasons one person is listed for in one group, in rule 9's order.

    `marks`: their rows in the group's latest held, submitted reports (through today), newest first.
    `last_touch_on`: the newest touch the viewer can see (rule 1), any date. `last_attended_on`: the
    newest meeting of this group they attended, ever (only needed on a missed streak).
    """
    reasons: list[Reason] = []
    missed = missed_run(marks)
    on_streak = missed is not None and missed.count >= MISSED_MEETINGS_MIN
    if missed is not None and on_streak:
        reasons.append(
            Reason(
                kind="missedMeetings",
                group_id=group_id,
                count=missed.count,
                # "Since joining": a meeting before this period began doesn't say they came.
                last_attended=last_attended_on
                if last_attended_on and last_attended_on >= joined_at
                else None,
                latest_missed=missed.latest.meeting_date,
                latest_report_id=missed.latest.report_id,
                check_from=missed.latest.meeting_date,
            )
        )
    if not on_streak:
        church = no_church_run(marks, sunday_of)
        if church is not None:
            reasons.append(
                Reason(
                    kind="noChurch",
                    group_id=group_id,
                    sundays=church.sundays,
                    latest_missed=church.latest.meeting_date,
                    latest_report_id=church.latest.report_id,
                    check_from=church.latest_sunday,
                )
            )
    days_in_group = (today - joined_at).days
    touched_since_joining = last_touch_on is not None and last_touch_on >= joined_at
    if NEW_GRACE_DAYS <= days_in_group <= NEW_IN_GROUP_DAYS and not touched_since_joining:
        reasons.append(Reason(kind="new", group_id=group_id, joined_at=joined_at))
    if days_in_group > NEW_IN_GROUP_DAYS and not on_streak:
        coming = any(m.rank <= QUIET_RECENT_REPORTS and m.attended_group for m in marks)
        since = (today - last_touch_on).days if last_touch_on is not None else None
        if coming and (since is None or since >= QUIET_DAYS):
            reasons.append(Reason(kind="quiet", group_id=group_id, days_since_touch=since))
    return reasons


def reason_sort_key(reason: Reason) -> tuple[int, int]:
    """Rule 15, inside one kind: streak (most first), Sundays (most first), join date (oldest first),
    time since the last touch (longest first; never touched is the longest)."""
    rank = REASON_ORDER.index(reason.kind)
    if reason.kind == "missedMeetings":
        return rank, -(reason.count or 0)
    if reason.kind == "noChurch":
        return rank, -(reason.sundays or 0)
    if reason.kind == "new":
        return rank, (reason.joined_at or date.max).toordinal()
    return rank, -(reason.days_since_touch if reason.days_since_touch is not None else 10**9)
