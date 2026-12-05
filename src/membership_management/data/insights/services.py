"""People to check on (insights spec, Part 1, rules 1-11 and 15).

Everything is read in a handful of set-based queries over all the groups in scope (rule 34) and the
rules themselves are the pure functions in `rules.py`.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from datetime import date, timedelta

from sqlalchemy.orm import Session

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.insights import queries
from membership_management.data.insights.results import (
    AttendanceMarkRow,
    CareEvidenceRow,
    CheckedOn,
    ClosedPeriodRow,
    GroupPersonRow,
    GroupRef,
    LastAttendedRow,
    LastTouch,
    Mark,
    PeopleToCheckOn,
    PersonItem,
    Reason,
    TouchKind,
    TouchRow,
)
from membership_management.data.insights.rules import (
    CHECKABLE,
    MISSED_MEETINGS_MIN,
    missed_run,
    reason_sort_key,
    reasons_for,
    unbroken_start,
)
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.access_rules import SmallGroupScope
from membership_management.data.small_groups.models import SmallGroup
from membership_management.data.small_groups.results import PersonKey, person_key
from membership_management.data.small_groups.services import MISSED_STREAK_REPORT_WINDOW, church_sunday
from membership_management.data.text_order import name_sort_key

# When two kinds of touch share the newest date, the one shown (the most deliberate first).
_TOUCH_PRIORITY: tuple[TouchKind, ...] = ("careLog", "observation", "tag", "conversation", "care")


class GroupNotReachableError(Exception):
    """`groupId` is outside the caller's reach (or doesn't exist)."""


def _ids(people: Iterable[PersonKey], kind: str) -> list[int]:
    return sorted({person_id for k, person_id in people if k == kind})


def _last_touches(
    session: Session,
    people: Collection[PersonKey],
    *,
    viewer: CareLogViewer,
    scope: SmallGroupScope,
    observation_groups: frozenset[int] | None,
    church_timezone: str,
) -> dict[PersonKey, LastTouch]:
    """Rules 1 and 2: each person's newest touch the viewer can see."""
    query = queries.touches_query(
        viewer=viewer,
        scope=scope,
        observation_groups=observation_groups,
        member_ids=_ids(people, "member"),
        guest_ids=_ids(people, "guest"),
        church_timezone=church_timezone,
    )
    if query is None:
        return {}
    best: dict[PersonKey, LastTouch] = {}
    for row in all_as(session, query, TouchRow):
        key = person_key(row.member_id, row.guest_id)
        touch = LastTouch(row.touched_on, row.kind)
        current = best.get(key)
        if current is None or (touch.date, -_TOUCH_PRIORITY.index(touch.kind)) > (
            current.date,
            -_TOUCH_PRIORITY.index(current.kind),
        ):
            best[key] = touch
    return best


def _marks_by_person(
    session: Session, group_ids: Collection[int], today: date
) -> dict[tuple[int, PersonKey], list[Mark]]:
    """Each person's rows in each group's latest held, submitted reports through today, newest first."""
    rows = all_as(
        session,
        # `before = tomorrow`, so a report filed for today counts (rule 5).
        queries.attendance_window_query(group_ids, today + timedelta(days=1), MISSED_STREAK_REPORT_WINDOW),
        AttendanceMarkRow,
    )
    marks: dict[tuple[int, PersonKey], list[Mark]] = defaultdict(list)
    for row in rows:  # already newest report first within a group
        marks[(row.group_id, person_key(row.member_id, row.guest_id))].append(
            Mark(
                row.report_id,
                row.meeting_date,
                row.rank,
                row.attended_group,
                row.attended_church,
                row.has_observation,
            )
        )
    return marks


def _stay_starts(session: Session, rows: Sequence[GroupPersonRow]) -> dict[tuple[int, PersonKey], date]:
    """When each person's unbroken time in each group began: a role change (one period closed and the next
    opened the same day) is not a new join. One query for everyone."""
    people = {person_key(row.member_id, row.guest_id) for row in rows}
    ended: dict[tuple[int, PersonKey], list[tuple[date, date]]] = defaultdict(list)
    query = queries.closed_periods_query(
        {row.group_id for row in rows}, _ids(people, "member"), _ids(people, "guest")
    )
    for period in all_as(session, query, ClosedPeriodRow):
        ended[(period.group_id, person_key(period.member_id, period.guest_id))].append(
            (period.joined_at, period.left_at)
        )
    return {
        (row.group_id, key): unbroken_start(row.joined_at, ended[(row.group_id, key)])
        for row in rows
        if (key := person_key(row.member_id, row.guest_id))
    }


def _last_attended(
    session: Session, wanted: Collection[tuple[int, PersonKey]]
) -> dict[tuple[int, PersonKey], date]:
    if not wanted:
        return {}
    people = {person for _, person in wanted}
    rows = all_as(
        session,
        queries.last_attended_query(
            {group_id for group_id, _ in wanted}, _ids(people, "member"), _ids(people, "guest")
        ),
        LastAttendedRow,
    )
    return {(row.group_id, person_key(row.member_id, row.guest_id)): row.last_attended for row in rows}


def _checked_on(
    reasons: Sequence[Reason],
    person: PersonKey,
    entries: Sequence[CareEvidenceRow],
    marks: dict[tuple[int, PersonKey], list[Mark]],
    observation_groups: frozenset[int] | None,
) -> CheckedOn | None:
    """Rule 10. Every reason must be a checkable one and have its own evidence: a done care log entry
    dated on or after its latest miss (or Sunday), or an observation on the person's row of that
    latest miss. `new` and `quiet` never become *Checked on*."""
    if not reasons or any(reason.kind not in CHECKABLE for reason in reasons):
        return None
    found: list[CheckedOn] = []
    for reason in reasons:
        if reason.check_from is None:  # set for every checkable reason
            return None
        entry = max(
            (e for e in entries if e.occurred_on >= reason.check_from),
            key=lambda e: (e.occurred_on, e.entry_id),
            default=None,
        )
        if entry is not None:
            found.append(
                CheckedOn(
                    "careLog",
                    entry.occurred_on,
                    entry_id=entry.entry_id,
                    kind=str(entry.kind),
                    by_name=entry.author_name,
                )
            )
            continue
        in_audience = observation_groups is None or reason.group_id in observation_groups
        noted = next(
            (
                m
                for m in marks.get((reason.group_id, person), ())
                if m.report_id == reason.latest_report_id and m.has_observation
            ),
            None,
        )
        if noted is None or not in_audience:
            return None
        found.append(CheckedOn("observation", noted.meeting_date, report_id=noted.report_id))
    # The newest evidence; on the same date a care log entry is shown over an observation.
    return max(found, key=lambda c: (c.date, c.via == "careLog"))


def _item_sort_key(item: PersonItem) -> tuple[tuple[int, int], tuple[str, str], tuple[str, int]]:
    return reason_sort_key(item.reasons[0]), name_sort_key(item.name), item.person


def people_to_check_on(
    session: Session,
    *,
    viewer: CareLogViewer,
    scope: SmallGroupScope,
    observation_groups: frozenset[int] | None,
    today: date,
    church_timezone: str,
    group_id: int | None = None,
) -> PeopleToCheckOn:
    """Who may need a call or a visit (rules 3-11), for the groups in `scope` or just `group_id`.

    Raises `GroupNotReachableError` when `group_id` is outside the scope or doesn't exist. A scoped caller
    who leads nothing gets an empty answer without a query.
    """
    if group_id is not None and (not scope.includes(group_id) or session.get(SmallGroup, group_id) is None):
        raise GroupNotReachableError
    group_ids: frozenset[int] | None = None if scope.full else scope.group_ids
    if group_id is not None:
        group_ids = frozenset({group_id})
    if group_ids is not None and not group_ids:
        return PeopleToCheckOn(today=today, items=[], open_count=0, checked_count=0)

    rows = all_as(session, queries.people_of_groups_query(group_ids, viewer.member_id), GroupPersonRow)
    if not rows:
        return PeopleToCheckOn(today=today, items=[], open_count=0, checked_count=0)
    people = {person_key(row.member_id, row.guest_id) for row in rows}
    marks = _marks_by_person(session, {row.group_id for row in rows}, today)
    stays = _stay_starts(session, rows)

    # Only people on a missed streak need to say when they last came.
    streaking = {
        (row.group_id, person_key(row.member_id, row.guest_id))
        for row in rows
        if (run := missed_run(marks.get((row.group_id, person_key(row.member_id, row.guest_id)), ())))
        and run.count >= MISSED_MEETINGS_MIN
    }
    last_attended = _last_attended(session, streaking)
    touches = _last_touches(
        session,
        people,
        viewer=viewer,
        scope=scope,
        observation_groups=observation_groups,
        church_timezone=church_timezone,
    )

    items: dict[PersonKey, PersonItem] = {}
    for row in rows:
        key = person_key(row.member_id, row.guest_id)
        touch = touches.get(key)
        reasons = reasons_for(
            group_id=row.group_id,
            joined_at=stays[(row.group_id, key)],
            marks=marks.get((row.group_id, key), ()),
            last_touch_on=touch.date if touch else None,
            last_attended_on=last_attended.get((row.group_id, key)),
            today=today,
            sunday_of=church_sunday,
        )
        if not reasons:
            continue
        item = items.setdefault(key, PersonItem(person=key, name=row.name, last_touch=touch))
        item.reasons.extend(reasons)
        item.groups.append(GroupRef(row.group_id, row.group_name))

    # The same person in two groups: one item, the reasons in rule 9's order (stable across groups) and the
    # groups by name without accents.
    for item in items.values():
        item.reasons.sort(key=reason_sort_key)
        item.groups.sort(key=lambda g: (name_sort_key(g.name), g.id))

    _mark_checked_on(session, list(items.values()), viewer, marks, observation_groups)

    open_items = sorted((i for i in items.values() if i.checked_on is None), key=_item_sort_key)
    checked_items = sorted((i for i in items.values() if i.checked_on is not None), key=_item_sort_key)
    return PeopleToCheckOn(
        today=today,
        items=[*open_items, *checked_items],
        open_count=len(open_items),
        checked_count=len(checked_items),
    )


def _mark_checked_on(
    session: Session,
    items: Sequence[PersonItem],
    viewer: CareLogViewer,
    marks: dict[tuple[int, PersonKey], list[Mark]],
    observation_groups: frozenset[int] | None,
) -> None:
    """Sets `checked_on` on the items it applies to, with one query for all their care log entries."""
    candidates = [i for i in items if i.reasons and all(r.kind in CHECKABLE for r in i.reasons)]
    if not candidates:
        return
    people = [i.person for i in candidates]
    since = min(r.check_from for i in candidates for r in i.reasons if r.check_from is not None)
    query = queries.care_evidence_query(viewer, _ids(people, "member"), _ids(people, "guest"), since)
    entries: dict[PersonKey, list[CareEvidenceRow]] = defaultdict(list)
    if query is not None:
        for entry in all_as(session, query, CareEvidenceRow):
            entries[person_key(entry.member_id, entry.guest_id)].append(entry)
    for item in candidates:
        item.checked_on = _checked_on(
            item.reasons, item.person, entries[item.person], marks, observation_groups
        )
