from datetime import date, datetime
from typing import TYPE_CHECKING, Literal, NamedTuple

from membership_management.data.care.models import CareLogEntry, CareLogKind, CareStatus, CareVisibility
from membership_management.data.guests.models import GuestInactiveReason, GuestStatus
from membership_management.data.members.models import MemberInactiveReason, MemberStatus
from membership_management.data.small_groups.models import (
    ConversationSide,
    ConversationStatus,
    GroupAudience,
    ReportSection,
    ReportStatus,
    SmallGroup,
    SmallGroupRole,
)

if TYPE_CHECKING:
    # report_items imports PersonKey from here; annotations are evaluated lazily.
    from membership_management.data.prayer.lists import PrayerRow
    from membership_management.data.small_groups.report_items import Segment

# A member or a guest, as in an attendance row: ("member", id) or ("guest", id).
PersonKey = tuple[Literal["member", "guest"], int]


def person_key(member_id: int | None, guest_id: int | None) -> PersonKey:
    """The key of whoever a row is about: exactly one of the two ids is set."""
    if member_id is not None:
        return ("member", member_id)
    if guest_id is not None:
        return ("guest", guest_id)
    raise ValueError("a row needs a member or a guest")


class SmallGroupSummary(NamedTuple):
    id: int
    name: str
    audience: GroupAudience
    meeting_address: str | None
    meeting_day: int | None
    closed_at: date | None
    # Members only; guests are counted apart (guest-small-groups rule 20).
    active_member_count: int
    active_guest_count: int
    leader_member_id: int | None
    leader_name: str | None


class SmallGroupActiveMember(NamedTuple):
    member_id: int
    member_name: str
    role: SmallGroupRole
    joined_at: date


class SmallGroupActiveGuest(NamedTuple):
    guest_id: int
    guest_name: str
    joined_at: date


class GuestStanding(NamedTuple):
    """How a guest in a guest group is doing, for the group detail."""

    guest_id: int
    missed_streak: int
    last_attended_date: date | None


class OtherGroup(NamedTuple):
    """The guest group a guest is active in, as much as a caller outside its scope may learn (rule 7)."""

    id: int
    name: str
    joined_at: date


class RosterPeriod(NamedTuple):
    # Exactly one of the two ids.
    member_id: int | None
    guest_id: int | None
    name: str
    role: SmallGroupRole
    joined_at: date
    left_at: date | None
    period_id: int


class AttendanceMark(NamedTuple):
    # Exactly one of the two ids, as in the attendance row.
    member_id: int | None
    guest_id: int | None
    attended_group: bool


class RosterPerson(NamedTuple):
    """Someone who belongs in a report for a date, with the role they held that day: a member, or a
    guest of a guest group (always a plain participant)."""

    # Exactly one of the two ids.
    member_id: int | None
    guest_id: int | None
    name: str
    role: SmallGroupRole
    joined_at: date
    missed_streak: int

    @property
    def key(self) -> PersonKey:
        return person_key(self.member_id, self.guest_id)


class ExistingReport(NamedTuple):
    """The report holding a roster's date. A draft the caller can't see has no id, only who started it."""

    status: ReportStatus
    id: int | None = None
    held: bool | None = None
    version: int | None = None
    started_by_name: str | None = None


class ReportRoster(NamedTuple):
    people: list[RosterPerson]
    existing: ExistingReport | None = None


class AttendanceInput(NamedTuple):
    # Exactly one of the two ids.
    member_id: int | None
    guest_id: int | None
    # Null only on a draft.
    attended_group: bool | None
    attended_church: bool | None
    observation: str | None


# A report's items as sent: per section, each item's segments (person segments carry ids only).
SectionsInput = dict[ReportSection, list[list["Segment"]]]


class ReportInput(NamedTuple):
    """The body of a create or edit, already trimmed (blank text is None)."""

    meeting_date: date
    address: str | None
    attendances: list[AttendanceInput]
    # A no meeting (held False) carries no items or attendances, only the optional reason.
    held: bool = True
    not_held_reason: str | None = None
    # Create only: delete the date's no meeting and insert this held report in one transaction.
    replaces_no_meeting: bool = False
    # The items of a held report; None for a no meeting.
    sections: SectionsInput | None = None
    # The `prayerRequestId` the client sent for each item of `sections`, in the same order (None for an
    # item with no link). Prayer requests rules 7, 9 and 10.
    prayer_request_links: dict[ReportSection, list[int | None]] | None = None
    # Create only; an edit never changes the status (submitting has its own route). A no meeting is
    # always submitted.
    status: ReportStatus = ReportStatus.SUBMITTED
    # Create of a no meeting only: delete the date's draft and insert the no meeting in one transaction.
    replaces_draft: bool = False


class DraftViewer(NamedTuple):
    """What decides whether a caller sees a draft (report auto-save rule 14): the member they are linked
    to, if any, and the groups that member leads or co-leads."""

    member_id: int | None
    led_group_ids: frozenset[int]


class ReportOnDate(NamedTuple):
    """The report holding a group's date (one at most)."""

    id: int
    small_group_id: int
    held: bool
    status: ReportStatus
    version: int
    started_by_member_id: int
    started_by_name: str


class ClosedGroup(NamedTuple):
    small_group: SmallGroup
    discarded_drafts: int


class ReportItemRow(NamedTuple):
    id: int
    report_id: int
    section: ReportSection
    text: str
    # Prayer requests spec: the request a prayer item created / a praise item answers.
    prayer_request_id: int | None = None


class TaggedPersonRow(NamedTuple):
    kind: Literal["member", "guest"]
    id: int
    name: str
    inactive: bool


class TagSearchRow(NamedTuple):
    kind: Literal["member", "guest"]
    id: int
    name: str
    phone: str | None
    in_this_group: bool


class PersonGroupRow(NamedTuple):
    # Exactly one of the two ids.
    member_id: int | None
    guest_id: int | None
    id: int
    name: str
    audience: GroupAudience
    role: SmallGroupRole


class PersonGroup(NamedTuple):
    id: int
    name: str
    audience: GroupAudience
    role: SmallGroupRole


class TaggablePerson(NamedTuple):
    """A tag search row: only what tells people apart (report tags rules 8 and 10)."""

    person: PersonKey
    name: str
    in_this_group: bool
    # Open groups the person is active in today, by name.
    groups: list[PersonGroup]
    # Guests only: the last 4 digits of their phone, None when it has fewer.
    phone_last4: str | None


class ReportItemView(NamedTuple):
    """An item with its person segments named (current names)."""

    id: int
    section: ReportSection
    segments: list["Segment"]
    # The raw link; the API decides whether the viewer sees the request and gets the id back.
    prayer_request_id: int | None = None


class ReportAttendanceView(NamedTuple):
    # Exactly one of the two ids.
    member_id: int | None
    guest_id: int | None
    name: str
    role: SmallGroupRole
    # Start of the membership period covering the meeting date; None if memberships were edited since.
    joined_at: date | None
    # Null only while the report is a draft.
    attended_group: bool | None
    attended_church: bool | None
    missed_streak: int
    # Always None when the viewer may not see observations (rule 9), so no mapping can leak one.
    observation: str | None


class ReportDetail(NamedTuple):
    id: int
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience
    small_group_meeting_address: str | None
    small_group_closed_at: date | None
    meeting_date: date
    address: str | None
    # By section, then position.
    items: list[ReportItemView]
    # Null while the report is a draft.
    submitted_by_member_id: int | None
    submitted_by_name: str | None
    submitted_at: datetime | None
    observations_visible: bool
    attendances: list[ReportAttendanceView]
    held: bool
    not_held_reason: str | None
    # Threads on the report; the delete dialog says they go with it. Not an observation: always set.
    conversation_count: int
    # The church-wide no meeting week the report belongs to, if any.
    no_meeting_week_id: int | None
    status: ReportStatus
    version: int
    started_by_member_id: int
    started_by_name: str
    started_at: datetime
    # The member is None for an unlinked admin's edit; `last_edited_at` is still set.
    last_edited_by_member_id: int | None
    last_edited_by_name: str | None
    last_edited_at: datetime | None


class ReportGroupRow(NamedTuple):
    id: int
    name: str
    audience: GroupAudience
    meeting_day: int | None
    closed_at: date | None


class DraftRow(NamedTuple):
    """A draft with its progress. Show it only to those `can_see_draft` lets through."""

    id: int
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience
    small_group_closed_at: date | None
    meeting_date: date
    started_by_member_id: int
    started_by_name: str
    # Rows with both answers.
    answered_count: int
    roster_count: int
    last_saved_at: datetime


class FiledReportRow(NamedTuple):
    id: int
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience
    small_group_closed_at: date | None
    meeting_date: date
    submitted_by_member_id: int
    submitted_by_name: str
    submitted_at: datetime
    roster_count: int
    attended_group_count: int
    attended_church_count: int
    held: bool
    not_held_reason: str | None
    no_meeting_week_id: int | None


class NotFiledMeeting(NamedTuple):
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience
    small_group_closed_at: date | None
    meeting_date: date
    # A draft the caller can't see is in progress for that meeting (report auto-save rule 15).
    has_draft: bool = False
    draft_started_by_name: str | None = None


class ReportDate(NamedTuple):
    report_id: int
    small_group_id: int
    meeting_date: date
    held: bool


class LeadershipPeriod(NamedTuple):
    small_group_id: int
    joined_at: date
    left_at: date | None


class RecentMeeting(NamedTuple):
    """A date rule 10 looks at, with the report filed on it (None when not filed)."""

    date: date
    report_id: int | None
    # None when not filed.
    held: bool | None = None


class GroupRole(NamedTuple):
    small_group_id: int
    role: SmallGroupRole


class ReportCounts(NamedTuple):
    all: int
    # Held reports only; a no meeting counts under `not_held`.
    filed: int
    not_held: int
    not_filed: int
    draft: int = 0


class ReportPage(NamedTuple):
    items: list[FiledReportRow | NotFiledMeeting | DraftRow]
    counts: ReportCounts
    total: int


class GroupReportSummary(NamedTuple):
    group: ReportGroupRow
    role: SmallGroupRole | None
    last_report: FiledReportRow | None
    not_filed_dates: list[date]
    # An active leader or co-leader today.
    has_leader: bool
    # Newest first; `not_filed_dates` is the entries without a report.
    recent_meetings: list[RecentMeeting]
    # The newest draft the caller sees; `last_report` and the not-filed dates ignore drafts.
    draft: DraftRow | None = None


WeekStatus = Literal["submitted", "notHeld", "notFiled", "today", "upcoming", "noLeader", "noMeetingDay"]


class WeekReportRow(NamedTuple):
    """A report dated in the week, with counts only: observation text never leaves the database."""

    id: int
    small_group_id: int
    meeting_date: date
    roster_count: int
    attended_group_count: int
    attended_church_count: int
    observation_count: int
    submitted_by_member_id: int
    submitted_by_name: str
    held: bool
    not_held_reason: str | None
    no_meeting_week_id: int | None


class ActiveLeaderRow(NamedTuple):
    small_group_id: int
    member_id: int
    member_name: str
    role: SmallGroupRole


class WeekLeader(NamedTuple):
    member_id: int
    name: str
    role: SmallGroupRole


class WeekGroup(NamedTuple):
    group: ReportGroupRow
    leaders: list[WeekLeader]
    status: WeekStatus
    # The week's date on the group's meeting day (even when the report is on another day).
    meeting_date: date | None
    reports: list[WeekReportRow]
    # On `notFiled` and `today` rows only: a draft is in progress (a label; report auto-save rule 15).
    has_draft: bool = False


class NoMeetingWeekRow(NamedTuple):
    """A church-wide no meeting week; `linked_count` is the reports still linked to it."""

    id: int
    week_start: date
    reason: str | None
    created_by_member_id: int
    created_by_name: str
    created_at: datetime
    updated_at: datetime
    linked_count: int


class NoMeetingWeekMark(NamedTuple):
    """What one mark of a church-wide no meeting week did."""

    week: NoMeetingWeekRow
    # False when the week was already marked (a re-run): its reason was kept.
    created: bool
    marked: int
    skipped_reported: int
    skipped_no_meeting_day: int


class ReportWeek(NamedTuple):
    week_start: date
    week_end: date
    today: date
    is_current_week: bool
    groups: list[WeekGroup]
    # Set when the week is marked church-wide.
    no_meeting_week: NoMeetingWeekRow | None


class SharedReportRow(NamedTuple):
    report_id: int
    meeting_date: date
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience


class SharedEntry(NamedTuple):
    """A held report's items, with the group's leaders today."""

    report_id: int
    meeting_date: date
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience
    leaders: list[WeekLeader]
    # By section, then position.
    items: list[ReportItemView]


StillToReportStatus = Literal["notFiled", "today", "upcoming"]


class StillToReport(NamedTuple):
    group: ReportGroupRow
    status: StillToReportStatus
    meeting_date: date


class ReportShared(NamedTuple):
    week_start: date
    week_end: date
    today: date
    is_current_week: bool
    entries: list[SharedEntry]
    # Open groups that may still add texts this week (or didn't, in a past week), as the week view.
    still_to_report: list[StillToReport]


class ConversationMember(NamedTuple):
    member_id: int
    name: str


class ConversationPerson(NamedTuple):
    """Who a thread is about: a member or a guest (never set for a section thread)."""

    type: Literal["member", "guest"]
    id: int
    name: str


class ConversationSummary(NamedTuple):
    """A thread's row indicator on the report detail. `unread` and `needs_my_reply` are the caller's."""

    id: int
    # The anchor: a member, a guest or a report section, exactly one.
    member_id: int | None
    guest_id: int | None
    # Null for a section thread.
    person: ConversationPerson | None
    section: ReportSection | None
    status: ConversationStatus
    comment_count: int
    unread: bool
    needs_my_reply: bool
    last_comment_at: datetime


class ConversationSummaries(NamedTuple):
    conversations: list[ConversationSummary]
    total: int
    needs_my_reply: int


class CommentAuthor(NamedTuple):
    member_id: int
    name: str
    side: ConversationSide


class ConversationComment(NamedTuple):
    id: int
    author: CommentAuthor
    # None once deleted: the stored text is never returned again.
    body: str | None
    created_at: datetime
    edited_at: datetime | None
    deleted: bool
    # Written by the caller (author_user_id is the caller's sub).
    mine: bool


class ConversationThread(NamedTuple):
    id: int
    # The anchor: a member (`member_id`, with their name), a guest or a report section, exactly one.
    member_id: int | None
    member_name: str | None
    guest_id: int | None
    # Null for a section thread.
    person: ConversationPerson | None
    section: ReportSection | None
    status: ConversationStatus
    resolved_by: ConversationMember | None
    resolved_at: datetime | None
    # First comment by someone else after the caller's last_read_at; None if none.
    first_unread_comment_id: int | None
    comments: list[ConversationComment]
    # Care-sharing Part 2: set for a care log entry's thread (then every anchor above is empty).
    care_log_entry_id: int | None = None


class InboxGroup(NamedTuple):
    id: int
    name: str
    closed: bool
    audience: GroupAudience


class InboxReport(NamedTuple):
    id: int
    meeting_date: date


class InboxLastComment(NamedTuple):
    author_name: str
    mine: bool
    deleted: bool
    # First 160 characters of the newest non-deleted comment, whitespace collapsed; None if all deleted.
    excerpt: str | None
    created_at: datetime


class InboxCareLogEntry(NamedTuple):
    """What a care thread is about (care-sharing Part 2, rule 23): the entry, with its people."""

    id: int
    kind: CareLogKind
    occurred_on: date
    people: list[ConversationPerson]


class InboxRow(NamedTuple):
    id: int
    status: ConversationStatus
    needs_my_reply: bool
    unread: bool
    # None for a section thread, and for a guest's (`person` has them).
    member: ConversationMember | None
    # Who the thread is about, a member or a guest; None for a section thread.
    person: ConversationPerson | None
    section: ReportSection | None
    # Both None exactly when `care_log_entry` is set.
    group: InboxGroup | None
    report: InboxReport | None
    last_comment: InboxLastComment
    resolved_by: ConversationMember | None
    comment_count: int
    care_log_entry: InboxCareLogEntry | None = None


class InboxCounts(NamedTuple):
    reply: int
    open: int
    resolved: int
    unread: int


class ConversationBadge(NamedTuple):
    """`GET /report-conversations/counts`: the gold number and the unread dot (rule 17)."""

    needs_my_reply: int
    has_unread: bool


class InboxPage(NamedTuple):
    items: list[InboxRow]
    counts: InboxCounts
    total: int


class TimelineReportRow(NamedTuple):
    """A held report the person is on the attendance list of or tagged in, before visibility."""

    report_id: int
    meeting_date: date
    small_group_id: int
    small_group_name: str
    small_group_audience: GroupAudience
    # None for all four when the person is only tagged (no attendance line).
    attended_group: bool | None
    attended_church: bool | None
    observation: str | None
    submitted_by_member_id: int
    submitted_by_name: str


class TimelinePeriod(NamedTuple):
    """One of the person's membership periods; the role on a meeting date comes from the covering one."""

    small_group_id: int
    role: SmallGroupRole
    joined_at: date
    left_at: date | None
    period_id: int


class TimelineGroup(NamedTuple):
    id: int
    name: str
    audience: GroupAudience


class TimelineAttendance(NamedTuple):
    # The person's role in the group on the meeting date; None when no period covers it.
    role: SmallGroupRole | None
    attended_group: bool
    attended_church: bool


class TimelineObservation(NamedTuple):
    text: str
    submitted_by_member_id: int
    submitted_by_name: str


class TimelineRow(NamedTuple):
    report_id: int
    meeting_date: date
    small_group: TimelineGroup
    # None when the person isn't on the list, or the caller isn't in the report's observation audience.
    attendance: TimelineAttendance | None
    observation: TimelineObservation | None
    # Only items tagging the person that the caller may see, by section then position.
    items: list[ReportItemView]


class TimelineReportEntry(NamedTuple):
    entry_date: date
    row: TimelineRow


class TimelineGroupRow(NamedTuple):
    id: int
    name: str
    audience: GroupAudience
    earliest_date: date


class TimelineStatusRow(NamedTuple):
    effective_date: date
    status: MemberStatus | GuestStatus
    reason: MemberInactiveReason | GuestInactiveReason | None
    note: str | None
    # The member linked to whoever made the change; None when there is none.
    changed_by_member_id: int | None
    changed_by_name: str | None


class TimelineStatusEntry(NamedTuple):
    entry_date: date
    change: TimelineStatusRow


class TimelineCareLogEntry(NamedTuple):
    """A care log entry about the person (care spec rule 13), on the date it happened or is planned."""

    entry_date: date
    entry: CareLogEntry


class TimelineCare(NamedTuple):
    """A care about the person that the caller can open (care spec rule 38)."""

    id: int
    title: str
    status: CareStatus
    visibility: CareVisibility
    # (member id, name) of each owner.
    owners: list[tuple[int, str]]


class TimelineCareEntry(NamedTuple):
    """A care started or closed, on the church date it happened."""

    entry_date: date
    event: Literal["started", "closed"]
    care: TimelineCare


class TimelinePrayerEntry(NamedTuple):
    """A prayer request tagging the person, asked or answered, on that church date (prayer rule 27)."""

    entry_date: date
    event: Literal["requested", "answered"]
    row: "PrayerRow"


# What a timeline lists: one kind per source (`timeline_services.py`).
TimelineEntry = (
    TimelineReportEntry | TimelineStatusEntry | TimelineCareLogEntry | TimelineCareEntry | TimelinePrayerEntry
)


class TimelineCounts(NamedTuple):
    notes: int
    prayer: int
    praise: int
    follow_up: int
    # Care log entries listed (planned ones still ahead included); the four above count reports only.
    care_log: int
    # Cares started or closed in the list.
    care: int = 0


class PersonTimeline(NamedTuple):
    # None with `latest`.
    from_date: date | None
    to_date: date | None
    # The oldest visible entry's date, any kind and group; None when there is none.
    earliest_date: date | None
    # Groups with at least one visible report, any date.
    groups: list[TimelineGroup]
    # The report entries below: status entries aren't counted.
    counts: TimelineCounts
    # Newest first, every kind; with `latest`, the newest N of them.
    entries: list[TimelineEntry]
