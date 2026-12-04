"""What the leader activity queries return, and what its service builds from them (insights Part 2)."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import NamedTuple

from membership_management.data.small_groups.models import SmallGroupRole


class ReportStatRow(NamedTuple):
    """One submitted report: what rule 24's numbers need. `submitted_on` is the church date of
    `submitted_at`; the counts are of a held report's rows and items (0 for a no meeting)."""

    report_id: int
    meeting_date: date
    held: bool
    no_meeting_week_id: int | None
    submitted_on: date | None
    observation_count: int
    item_count: int


class LeaderRow(NamedTuple):
    """An active leader or co-leader of an open group (rule 23)."""

    group_id: int
    member_id: int
    name: str
    role: SmallGroupRole


class ElderCommentRow(NamedTuple):
    """An elder-side comment in the period and the first leaders-side comment after it in its thread."""

    group_id: int
    created_at: datetime
    replied_at: datetime | None


class CareLogCountRow(NamedTuple):
    member_id: int
    wrote: int
    plans_done: int
    plans_cancelled: int
    plans_past_due: int


class CountRow(NamedTuple):
    member_id: int
    total: int


class CaresOwnedRow(NamedTuple):
    member_id: int
    owned: int
    overdue: int


@dataclass(frozen=True)
class ReportNumbers:
    """Rule 24, for one group over the period."""

    expected: int
    filed: int
    not_held: int
    not_filed: int
    # None when nothing was submitted.
    median_days_to_submit: float | None
    submitted_within_2_days_share: float | None
    # None when no held report (or, for observations, when the viewer can't read them).
    observations_per_report: float | None
    items_per_report: float | None


@dataclass(frozen=True)
class ConversationNumbers:
    """Rule 25, for one group over the period."""

    median_reply_hours: float | None
    unanswered: int


@dataclass(frozen=True)
class PeopleReached:
    """Rule 26."""

    reached: int
    roster: int


@dataclass(frozen=True)
class GroupLeader:
    member_id: int
    name: str
    role: SmallGroupRole


@dataclass(frozen=True)
class GroupActivity:
    group_id: int
    group_name: str
    leaders: list[GroupLeader]
    reports: ReportNumbers
    conversations: ConversationNumbers
    people_reached: PeopleReached


@dataclass(frozen=True)
class PlanNumbers:
    done: int
    cancelled: int
    past_due: int


@dataclass(frozen=True)
class LeaderActivity:
    """Rules 27-29, for one leader."""

    member_id: int
    name: str
    group_ids: list[int]
    wrote: int
    took_part: int
    plans: PlanNumbers
    conversation_comments: int
    cares_owned: int
    cares_overdue: int


@dataclass
class Activity:
    first_day: date
    last_day: date
    weeks: int
    groups: list[GroupActivity] = field(default_factory=list)
    leaders: list[LeaderActivity] = field(default_factory=list)
