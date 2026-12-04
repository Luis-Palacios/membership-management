"""Leader activity (insights spec, Part 2, rules 22-32).

Computed on read in a handful of set-based queries over every group (and leader) in scope (rule 34); the
numbers themselves are the pure functions in `activity_rules.py`. Reports reuse reports rule 10's meeting
window (`recent_meetings`) over the period instead of the fixed 28 days.
"""

from collections import defaultdict
from collections.abc import Collection
from datetime import date

from sqlalchemy.orm import Session

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.insights import activity_queries as queries
from membership_management.data.insights.activity_results import (
    Activity,
    ElderCommentRow,
    GroupActivity,
    GroupLeader,
    LeaderRow,
    PeopleReached,
    ReportStatRow,
)
from membership_management.data.insights.activity_rules import (
    DEFAULT_WEEKS,
    PERIOD_WEEKS,
    conversation_numbers,
    period,
    report_numbers,
)
from membership_management.data.insights.queries import people_of_groups_query, touches_query
from membership_management.data.insights.results import GroupPersonRow, TouchRow
from membership_management.data.insights.services import GroupNotReachableError
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.access_rules import SmallGroupScope
from membership_management.data.small_groups.queries import report_groups_query
from membership_management.data.small_groups.results import (
    PersonKey,
    RecentMeeting,
    ReportGroupRow,
    person_key,
)
from membership_management.data.small_groups.services import church_sunday, recent_meetings

__all__ = ["DEFAULT_WEEKS", "PERIOD_WEEKS", "GroupNotReachableError", "leader_activity"]


def _groups_in_reach(
    session: Session,
    scope: SmallGroupScope,
    group_id: int | None,
    only_member_id: int | None,
) -> list[ReportGroupRow]:
    """The open groups the answer is about, by name. For everyone (`only_member_id` None) every open group;
    for one leader, the open groups they lead today inside the scope. `group_id` narrows it; one that isn't
    among them (outside the reach, unknown or closed) raises `GroupNotReachableError`."""
    only_ids: frozenset[int] | None = None
    if only_member_id is not None:
        led = {
            row.group_id for row in all_as(session, queries.leaders_query(None, only_member_id), LeaderRow)
        }
        only_ids = frozenset(g for g in led if scope.includes(g))
    elif not scope.full:
        only_ids = scope.group_ids
    if group_id is not None:
        if only_ids is not None and group_id not in only_ids:
            raise GroupNotReachableError
        only_ids = frozenset({group_id})
    if only_ids is not None and not only_ids:
        return []
    groups = [
        g for g in all_as(session, report_groups_query(only_ids), ReportGroupRow) if g.closed_at is None
    ]
    if group_id is not None and not groups:
        raise GroupNotReachableError
    return groups


def _report_stats(
    session: Session,
    meetings: dict[int, list[RecentMeeting]],
    first: date,
    last: date,
    church_timezone: str,
) -> tuple[dict[int, ReportStatRow], frozenset[date]]:
    report_ids = {m.report_id for ms in meetings.values() for m in ms if m.report_id is not None}
    stats = (
        {
            r.report_id: r
            for r in all_as(session, queries.report_stats_query(report_ids, church_timezone), ReportStatRow)
        }
        if report_ids
        else {}
    )
    weeks = frozenset(session.scalars(queries.no_meeting_week_starts_query(church_sunday(first), last)))
    return stats, weeks


def _comments_by_group(
    session: Session,
    group_ids: Collection[int],
    observation_groups: frozenset[int] | None,
    first: date,
    last: date,
    church_timezone: str,
) -> dict[int, list[ElderCommentRow]]:
    """Elder-side comments per group, only for the groups whose conversations the viewer reads."""
    readable = set(group_ids) if observation_groups is None else set(group_ids) & observation_groups
    comments: dict[int, list[ElderCommentRow]] = defaultdict(list)
    if not readable:
        return comments
    for row in all_as(
        session, queries.elder_comments_query(readable, first, last, church_timezone), ElderCommentRow
    ):
        comments[row.group_id].append(row)
    return comments


def _people_reached(
    session: Session,
    group_ids: Collection[int],
    *,
    viewer: CareLogViewer,
    scope: SmallGroupScope,
    observation_groups: frozenset[int] | None,
    first: date,
    last: date,
    church_timezone: str,
) -> dict[int, PeopleReached]:
    """Rule 26: per group, of its people today (rule 3) how many have a touch the viewer can see dated in
    the period. One roster query and one touches query for all the groups."""
    roster: dict[int, set[PersonKey]] = defaultdict(set)
    for row in all_as(session, people_of_groups_query(group_ids, viewer.member_id), GroupPersonRow):
        roster[row.group_id].add(person_key(row.member_id, row.guest_id))
    everyone = {person for people in roster.values() for person in people}
    touched: set[PersonKey] = set()
    query = touches_query(
        viewer=viewer,
        scope=scope,
        observation_groups=observation_groups,
        member_ids=sorted(i for kind, i in everyone if kind == "member"),
        guest_ids=sorted(i for kind, i in everyone if kind == "guest"),
        church_timezone=church_timezone,
        between=(first, last),
    )
    if query is not None:
        touched = {person_key(row.member_id, row.guest_id) for row in all_as(session, query, TouchRow)}
    return {
        group_id: PeopleReached(reached=len(roster[group_id] & touched), roster=len(roster[group_id]))
        for group_id in group_ids
    }


def leader_activity(
    session: Session,
    *,
    viewer: CareLogViewer,
    scope: SmallGroupScope,
    observation_groups: frozenset[int] | None,
    today: date,
    church_timezone: str,
    weeks: int = DEFAULT_WEEKS,
    group_id: int | None = None,
    only_member_id: int | None = None,
) -> Activity:
    """Every open group in the scope (or just `group_id`) with its leaders, over the last `weeks` weeks.

    `only_member_id` is *My activity*: the groups that member leads and only that member as a leader
    (rule 31). Raises `GroupNotReachableError` when `group_id` isn't one of the groups in reach.
    """
    first, last = period(today, weeks)
    result = Activity(first_day=first, last_day=last, weeks=weeks)
    groups = _groups_in_reach(session, scope, group_id, only_member_id)
    if not groups:
        return result
    ids = [g.id for g in groups]

    leaders_by_group: dict[int, list[GroupLeader]] = defaultdict(list)
    leader_rows = all_as(session, queries.leaders_query(ids, only_member_id), LeaderRow)
    for row in leader_rows:
        leaders_by_group[row.group_id].append(GroupLeader(row.member_id, row.name, row.role))

    meetings = recent_meetings(session, groups, first, last)
    stats, no_meeting_weeks = _report_stats(session, meetings, first, last, church_timezone)
    comments = _comments_by_group(session, ids, observation_groups, first, last, church_timezone)
    reached = _people_reached(
        session,
        ids,
        viewer=viewer,
        scope=scope,
        observation_groups=observation_groups,
        first=first,
        last=last,
        church_timezone=church_timezone,
    )
    result.groups = [
        GroupActivity(
            group_id=g.id,
            group_name=g.name,
            leaders=leaders_by_group.get(g.id, []),
            reports=report_numbers(
                meetings.get(g.id, []),
                stats,
                no_meeting_weeks,
                church_sunday,
                observations_visible=observation_groups is None or g.id in observation_groups,
            ),
            conversations=conversation_numbers(comments.get(g.id, [])),
            people_reached=reached[g.id],
        )
        for g in groups
    ]
    return result
