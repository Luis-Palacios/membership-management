"""What the insights queries return, and what the service builds from them."""

from dataclasses import dataclass, field
from datetime import date
from typing import Literal, NamedTuple

from membership_management.data.small_groups.results import PersonKey

TouchKind = Literal["observation", "careLog", "tag", "conversation", "care"]
ReasonKind = Literal["missedMeetings", "noChurch", "new", "quiet"]


class GroupPersonRow(NamedTuple):
    """One person's current period as a plain participant of an open group (rule 3)."""

    group_id: int
    group_name: str
    member_id: int | None
    guest_id: int | None
    name: str
    joined_at: date


class ClosedPeriodRow(NamedTuple):
    group_id: int
    member_id: int | None
    guest_id: int | None
    joined_at: date
    left_at: date


class AttendanceMarkRow(NamedTuple):
    """One attendance row of one of a group's latest held, submitted reports; `rank` 1 is the newest."""

    group_id: int
    report_id: int
    meeting_date: date
    rank: int
    member_id: int | None
    guest_id: int | None
    attended_group: bool | None
    attended_church: bool | None
    has_observation: bool


class TouchRow(NamedTuple):
    """The newest date of one kind of pastoral touch about a person (rule 1)."""

    member_id: int | None
    guest_id: int | None
    kind: TouchKind
    touched_on: date


class LastAttendedRow(NamedTuple):
    group_id: int
    member_id: int | None
    guest_id: int | None
    last_attended: date


class CareEvidenceRow(NamedTuple):
    """A done care log entry the viewer can see, about a person (for *Checked on*, rule 10)."""

    member_id: int | None
    guest_id: int | None
    entry_id: int
    occurred_on: date
    kind: str
    author_name: str


class Mark(NamedTuple):
    """One person's row in one report of the window, newest first in a list of them."""

    report_id: int
    meeting_date: date
    rank: int
    attended_group: bool | None
    attended_church: bool | None
    has_observation: bool


@dataclass(frozen=True)
class Reason:
    """Why a person is listed for one group (rules 5-8). Only the fields of `kind` are set."""

    kind: ReasonKind
    group_id: int
    # missedMeetings: the run, when they last came (since joining; None = hasn't), the newest miss.
    count: int | None = None
    last_attended: date | None = None
    latest_missed: date | None = None
    # noChurch: how many Sundays in a row (at least NO_CHURCH_SUNDAYS).
    sundays: int | None = None
    # new
    joined_at: date | None = None
    # quiet: days since the last touch; None when there is none.
    days_since_touch: int | None = None
    # Where *Checked on* looks (rule 10): the report of the latest miss and the date a care log entry
    # must reach. Set for missedMeetings and noChurch only.
    latest_report_id: int | None = None
    check_from: date | None = None


@dataclass(frozen=True)
class LastTouch:
    date: date
    kind: TouchKind


@dataclass(frozen=True)
class CheckedOn:
    via: Literal["careLog", "observation"]
    date: date
    entry_id: int | None = None
    kind: str | None = None
    by_name: str | None = None
    report_id: int | None = None


@dataclass(frozen=True)
class GroupRef:
    id: int
    name: str


@dataclass
class PersonItem:
    person: PersonKey
    name: str
    groups: list[GroupRef] = field(default_factory=list)
    reasons: list[Reason] = field(default_factory=list)
    last_touch: LastTouch | None = None
    checked_on: CheckedOn | None = None


@dataclass(frozen=True)
class PeopleToCheckOn:
    today: date
    items: list[PersonItem]
    open_count: int
    checked_count: int
