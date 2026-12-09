from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Literal, NamedTuple

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.orm import Session

from membership_management.data.guests.models import Guest, GuestStatus
from membership_management.data.guests.services import (
    GuestInactiveError,
    GuestReactivation,
    NewGuest,
    add_guest,
    apply_reactivation,
    end_guest_period,
)
from membership_management.data.members.models import Member, MemberStatus
from membership_management.data.members.queries import tag_search_query
from membership_management.data.members.services import MemberInactiveError
from membership_management.data.prayer.report_sync import (
    check_item_links,
    release_report_requests,
    sync_report_requests,
)
from membership_management.data.query_helpers import all_as, first_as
from membership_management.data.small_groups.models import (
    GroupAudience,
    LeftReason,
    ReportConversation,
    ReportSection,
    ReportStatus,
    SmallGroup,
    SmallGroupMember,
    SmallGroupNoMeetingWeek,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupReportItem,
    SmallGroupReportItemPerson,
    SmallGroupRole,
    SmallGroupRosterPosition,
)
from membership_management.data.small_groups.queries import (
    active_guest_period_query,
    active_leaders_query,
    draft_rows_query,
    filed_reports_query,
    group_drafts_count_query,
    group_drafts_query,
    group_ids_with_draft_query,
    guests_last_attended_query,
    latest_guest_report_date_query,
    latest_report_ids_query,
    leadership_periods_query,
    led_small_group_ids_query,
    list_small_groups_query,
    member_active_roles_query,
    no_meeting_week_query,
    people_current_groups_query,
    people_query,
    recent_attendance_marks_query,
    report_dates_query,
    report_groups_query,
    report_in_scope_query,
    report_items_query,
    report_on_date_query,
    report_tagged_people_query,
    reported_group_ids_in_week_query,
    roster_periods_on_date_query,
    shared_reports_query,
    small_group_active_guests_query,
    small_group_active_members_query,
    week_reports_query,
)
from membership_management.data.small_groups.report_items import (
    Segment,
    segments_to_text,
    tagged_people,
    text_to_segments,
)
from membership_management.data.small_groups.report_reminder_notifications import clear_reminder_entries
from membership_management.data.small_groups.report_submitted_notifications import report_submitted_event
from membership_management.data.small_groups.results import (
    ActiveLeaderRow,
    AttendanceMark,
    ClosedGroup,
    DraftRow,
    DraftViewer,
    ExistingReport,
    FiledReportRow,
    GroupReportSummary,
    GroupRole,
    GuestStanding,
    LeadershipPeriod,
    NoMeetingWeekMark,
    NoMeetingWeekRow,
    NotFiledMeeting,
    OtherGroup,
    PersonGroup,
    PersonGroupRow,
    PersonKey,
    RecentMeeting,
    ReportAttendanceView,
    ReportCounts,
    ReportDate,
    ReportDetail,
    ReportGroupRow,
    ReportInput,
    ReportItemRow,
    ReportItemView,
    ReportOnDate,
    ReportPage,
    ReportRoster,
    ReportShared,
    ReportWeek,
    RosterPeriod,
    RosterPerson,
    SectionsInput,
    SharedEntry,
    SharedReportRow,
    SmallGroupActiveGuest,
    SmallGroupActiveMember,
    SmallGroupSummary,
    StillToReport,
    TaggablePerson,
    TaggedPersonRow,
    TagSearchRow,
    WeekGroup,
    WeekLeader,
    WeekReportRow,
    WeekStatus,
    person_key,
)
from membership_management.data.small_groups.roster_positions import (
    delete_roster_position,
    get_roster_positions,
    roster_sort_key,
)
from membership_management.data.text_order import fold
from membership_management.notifications.config import notification_settings

# Report tags rule 3.
MAX_ITEMS_PER_SECTION = 20
MAX_ITEM_LENGTH = 1024
MAX_TAGS_PER_ITEM = 10
# The old text columns are VARCHAR(1024); only items written with `sections` can add up to more.

# Tag search (report tags rule 8): church-wide from 2 characters, at most 10 rows.
TAG_SEARCH_MIN_LENGTH = 2
TAG_SEARCH_LIMIT = 10

# Reports looked at for a "missed the last N meetings" hint (rule 11); plenty for a hint.
MISSED_STREAK_REPORT_WINDOW = 12
# How far back a meeting without a report still counts as "not filed" (rule 10).
NOT_FILED_WINDOW_DAYS = 28

ReportListStatus = Literal["all", "filed", "notHeld", "notFiled", "draft"]


class SmallGroupAlreadyClosedError(Exception):
    """The group already has a closed_at date."""


class SmallGroupClosedError(Exception):
    """The group is closed, so its memberships can't change."""


class RosterChangedError(Exception):
    """The submitted roster does not match the group's active people."""


class MemberNotFoundError(Exception):
    """No member with the given ID exists."""


class MemberAlreadyInGroupError(Exception):
    """The member already has an active membership in the group."""


class JoinedInFutureError(Exception):
    """The join date is after today."""


class MembershipOverlapError(Exception):
    """The join date falls inside one of the member's earlier periods in the group."""


class ActiveMembershipNotFoundError(Exception):
    """The member has no active membership in the group."""


class LeaderAlreadyExistsError(Exception):
    """The group already has an active leader."""


class NotGuestGroupError(Exception):
    """Guests can only be in guest groups (rule 6)."""


class GuestNotFoundError(Exception):
    """No guest with the given ID exists."""


class GuestAlreadyInGroupError(Exception):
    """The guest already has an active period in this group."""


class GuestInAnotherGroupError(Exception):
    """The guest is active in another guest group and the caller didn't ask to move them (rule 7)."""

    def __init__(self, other_group: OtherGroup) -> None:
        super().__init__(other_group.id)
        self.other_group = other_group


class GuestPeriodOverlapError(Exception):
    """The join date overlaps an earlier period of the guest (in this or another group)."""


class LeftInFutureError(Exception):
    """The leave date is after today."""


class LeftTooEarlyError(Exception):
    """The leave date is before the period started or before a report that already has the guest's row."""


class ReportAlreadyExistsError(Exception):
    """The group already has a report for that meeting date (rule 1)."""

    def __init__(self, existing_id: int, existing_held: bool) -> None:
        super().__init__(existing_id)
        self.existing_id = existing_id
        self.existing_held = existing_held


class DraftInProgressError(Exception):
    """A draft the caller can't see holds the date (report auto-save rule 17)."""

    def __init__(self, started_by_name: str) -> None:
        super().__init__(started_by_name)
        self.started_by_name = started_by_name


class ReportVersionConflictError(Exception):
    """The report changed since the version the save or submit was based on (report auto-save rule 9)."""

    def __init__(
        self,
        version: int,
        changed_by_member_id: int | None,
        changed_by_name: str | None,
        changed_at: datetime | None,
    ) -> None:
        super().__init__(version)
        self.version = version
        self.changed_by_member_id = changed_by_member_id
        self.changed_by_name = changed_by_name
        self.changed_at = changed_at


class ReportGoneError(Exception):
    """The report was deleted while this request was on its way to writing it."""


class ReportAlreadySubmittedError(Exception):
    """Submit on a report that isn't a draft (report auto-save rule 5)."""


class ReportIncompleteError(Exception):
    """An answer is missing on a report that must be complete (report auto-save rule 5)."""


class ReportKindChangeError(Exception):
    """An edit would turn a meeting into a no meeting or back, or asked to replace one (rule 13)."""


class MemberRequiredToSubmitError(Exception):
    """The caller has no linked member, and submitting a report needs one (rule 5)."""


class FutureMeetingDateError(Exception):
    """The meeting date is after today in the church's time zone (rule 2)."""


class AttendanceMismatchError(Exception):
    """The attendance rows don't match the group's members on the meeting date (rule 3)."""


class NotGroupLeaderOnDateError(Exception):
    """A scoped caller didn't hold leader or co-leader in the group on the meeting date (rule 5)."""


class ReportItemsLimitError(Exception):
    """More than 20 items in a section, or more than 10 people tagged in one item (report tags rule 3)."""

    def __init__(self, section: ReportSection) -> None:
        super().__init__(section)
        self.section = section


class ReportItemTooLongError(Exception):
    """An item longer than 1024 characters, tokens included (report tags rule 3)."""

    def __init__(self, section: ReportSection) -> None:
        super().__init__(section)
        self.section = section


class UnknownTagError(Exception):
    """A tagged member or guest that doesn't exist."""


class InactiveTagError(Exception):
    """A member or guest newly tagged while inactive (report tags rule 7)."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class NoMeetingWeekNotFoundError(Exception):
    def __init__(self, week_id: int) -> None:
        super().__init__(week_id)
        self.week_id = week_id


class FutureWeekError(Exception):
    """The requested week starts after the latest week the caller may see (groups dashboard rule 4;
    next week for the week endpoint and church-wide no meeting)."""


def church_sunday(d: date) -> date:
    """The most recent Sunday on or before `d` (rule 12); `d` itself when it is a Sunday."""
    return d - timedelta(days=d.isoweekday() % 7)


def list_small_groups(
    session: Session, only_ids: frozenset[int] | None = None
) -> Sequence[SmallGroupSummary]:
    """All groups, or just `only_ids` (a scoped caller's groups; empty means none, without a query)."""
    if only_ids is not None and not only_ids:
        return []
    return all_as(session, list_small_groups_query(only_ids), SmallGroupSummary)


def get_led_small_group_ids(session: Session, member_id: int) -> frozenset[int]:
    """The group ids a member may work on as a scoped role: led now, or led when the group closed."""
    return frozenset(session.scalars(led_small_group_ids_query(member_id)))


def get_small_group(session: Session, small_group_id: int) -> SmallGroup | None:
    return session.get(SmallGroup, small_group_id)


def get_small_group_active_members(session: Session, small_group_id: int) -> Sequence[SmallGroupActiveMember]:
    return all_as(session, small_group_active_members_query(small_group_id), SmallGroupActiveMember)


def get_small_group_active_guests(
    session: Session, small_group_id: int, *, today: date
) -> list[tuple[SmallGroupActiveGuest, GuestStanding]]:
    """The guests currently in the group, by name, each with their missed streak in this group as of
    `today` and the last date they attended any group's meeting (None if never)."""
    guests = list(all_as(session, small_group_active_guests_query(small_group_id), SmallGroupActiveGuest))
    if not guests:
        return []
    ids = [g.guest_id for g in guests]
    streaks = missed_streaks_by_person(session, small_group_id, [("guest", i) for i in ids], today)
    last_attended = {
        row.guest_id: row.last_attended_date for row in session.execute(guests_last_attended_query(ids)).all()
    }
    return [
        (g, GuestStanding(g.guest_id, streaks[("guest", g.guest_id)], last_attended.get(g.guest_id)))
        for g in guests
    ]


def roster_on_date(
    session: Session,
    small_group_id: int,
    d: date,
    *,
    positions: Mapping[PersonKey, int] | None = None,
) -> list[RosterPerson]:
    """Everyone whose membership covers `d` (reports rule 3), ordered by custom position then default."""
    best: dict[PersonKey, RosterPeriod] = {}
    for period in all_as(session, roster_periods_on_date_query(small_group_id, d), RosterPeriod):
        key = person_key(period.member_id, period.guest_id)
        current = best.get(key)
        if current is None or _period_rank(period, d) > _period_rank(current, d):
            best[key] = period
    people = [
        RosterPerson(p.member_id, p.guest_id, p.name, p.role, p.joined_at, missed_streak=0)
        for p in best.values()
    ]
    resolved_positions = get_roster_positions(session, small_group_id) if positions is None else positions
    return sorted(people, key=lambda person: _roster_order(person, resolved_positions))


def _roster_order(
    person: RosterPerson | ReportAttendanceView,
    positions: Mapping[PersonKey, int] | None = None,
) -> tuple[bool, int, int, bool, str, int]:
    """Custom position first (unpositioned after), then leader, co-leaders, members, guests, by name."""
    key: PersonKey = (
        ("guest", person.guest_id) if person.guest_id is not None else ("member", person.member_id or 0)
    )
    return roster_sort_key(positions or {}, key=key, role=person.role, name=person.name)


def _period_rank(period: RosterPeriod, d: date) -> tuple[bool, date, int]:
    """Prefer the period still running at the end of `d` (a role change on `d`), else the latest."""
    return (period.left_at is None or period.left_at > d, period.joined_at, period.period_id)


def missed_streaks_by_person(
    session: Session, small_group_id: int, people: Sequence[PersonKey], before: date
) -> dict[PersonKey, int]:
    """Per member or guest, how many of the group's latest reports before `before` they missed in a row
    (reports rule 11).

    Counts the leading run of `attended_group = false`, newest report first; reports where the person
    has no row neither break nor extend it.
    """
    marks = all_as(
        session,
        recent_attendance_marks_query(small_group_id, before, MISSED_STREAK_REPORT_WINDOW),
        AttendanceMark,
    )
    streaks = dict.fromkeys(people, 0)
    attended_since: set[PersonKey] = set()
    for mark in marks:
        key = person_key(mark.member_id, mark.guest_id)
        if key not in streaks or key in attended_since:
            continue
        if mark.attended_group:
            attended_since.add(key)
        else:
            streaks[key] += 1
    return streaks


def missed_streaks(
    session: Session, small_group_id: int, member_ids: Sequence[int], before: date
) -> dict[int, int]:
    """`missed_streaks_by_person` for members only, keyed by member id."""
    by_person = missed_streaks_by_person(
        session, small_group_id, [("member", member_id) for member_id in member_ids], before
    )
    return {member_id: by_person[("member", member_id)] for member_id in member_ids}


def get_report_roster(
    session: Session, small_group: SmallGroup, d: date, *, today: date, viewer: DraftViewer
) -> ReportRoster:
    """Who goes in a report for `d`, their missed streaks, and the report already on `d`, if any."""
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    if d > today:
        raise FutureMeetingDateError
    people = roster_on_date(session, small_group.id, d)
    streaks = missed_streaks_by_person(session, small_group.id, [p.key for p in people], d)
    existing = first_as(session, report_on_date_query(small_group.id, d), ReportOnDate)
    return ReportRoster(
        people=[p._replace(missed_streak=streaks[p.key]) for p in people],
        existing=_existing_report(existing, viewer) if existing is not None else None,
    )


def _existing_report(existing: ReportOnDate, viewer: DraftViewer) -> ExistingReport:
    if existing.status == ReportStatus.DRAFT and not can_see_draft(existing, viewer):
        return ExistingReport(ReportStatus.DRAFT, started_by_name=existing.started_by_name)
    return ExistingReport(ReportStatus(existing.status), existing.id, existing.held, existing.version)


def get_report(
    session: Session, report_id: int, only_group_ids: frozenset[int] | None
) -> SmallGroupReport | None:
    """The report, or None when it doesn't exist or its group is outside `only_group_ids`."""
    if only_group_ids is not None and not only_group_ids:
        return None
    return session.scalars(report_in_scope_query(report_id, only_group_ids)).one_or_none()


def can_see_draft(report: SmallGroupReport | ReportOnDate | DraftRow, viewer: DraftViewer) -> bool:
    """Report auto-save rule 14: the group's current leaders and co-leaders, and whoever started it. No
    role sees other people's drafts. `led_group_ids` also holds closed groups, but those have no drafts."""
    return report.small_group_id in viewer.led_group_ids or (
        viewer.member_id is not None and report.started_by_member_id == viewer.member_id
    )


def observations_visible_to(*, sees_all_observations: bool, leads_group: bool) -> bool:
    """Rule 9: `sees_all_observations` (`smallGroupReports: viewObservations`), and the group's leaders."""
    return sees_all_observations or leads_group


def _attendance_person_name(attendance: SmallGroupReportAttendance) -> str:
    person = attendance.member if attendance.member is not None else attendance.guest
    if person is None:
        raise ValueError("an attendance row needs a member or a guest")
    return person.name


def build_report_detail(
    session: Session, report: SmallGroupReport, *, sees_all_observations: bool, leads_group: bool
) -> ReportDetail:
    """The report as a viewer may see it; rule 9 is decided once, here, and carried in the result."""
    observations_visible = observations_visible_to(
        sees_all_observations=sees_all_observations, leads_group=leads_group
    )
    positions = get_roster_positions(session, report.small_group_id)
    roster = {
        p.key: p
        for p in roster_on_date(session, report.small_group_id, report.meeting_date, positions=positions)
    }
    keys = [person_key(a.member_id, a.guest_id) for a in report.attendances]
    streaks = missed_streaks_by_person(session, report.small_group_id, keys, report.meeting_date)
    views = [
        ReportAttendanceView(
            member_id=a.member_id,
            guest_id=a.guest_id,
            name=_attendance_person_name(a),
            # Memberships edited after the report could drop someone from the roster: show a participant.
            role=roster[key].role if key in roster else SmallGroupRole.MEMBER,
            joined_at=roster[key].joined_at if key in roster else None,
            attended_group=a.attended_group,
            attended_church=a.attended_church,
            missed_streak=streaks[key],
            observation=a.observation if observations_visible else None,
        )
        for a, key in zip(report.attendances, keys, strict=True)
    ]
    views.sort(key=lambda view: _roster_order(view, positions))
    items = report_item_views(session, frozenset({report.id})).get(report.id, [])
    return ReportDetail(
        id=report.id,
        small_group_id=report.small_group_id,
        small_group_name=report.small_group.name,
        small_group_audience=report.small_group.audience,
        small_group_meeting_address=report.small_group.meeting_address,
        small_group_closed_at=report.small_group.closed_at,
        meeting_date=report.meeting_date,
        address=report.address,
        items=items,
        submitted_by_member_id=report.submitted_by_member_id,
        submitted_by_name=report.submitted_by.name if report.submitted_by is not None else None,
        submitted_at=report.submitted_at,
        observations_visible=observations_visible,
        attendances=views,
        held=report.held,
        not_held_reason=report.not_held_reason,
        conversation_count=session.scalar(
            select(func.count())
            .select_from(ReportConversation)
            .where(ReportConversation.report_id == report.id)
        )
        or 0,
        no_meeting_week_id=report.no_meeting_week_id,
        status=report.status,
        version=report.version,
        started_by_member_id=report.started_by_member_id,
        started_by_name=report.started_by.name,
        started_at=report.started_at,
        last_edited_by_member_id=report.last_edited_by_member_id,
        last_edited_by_name=report.last_edited_by.name if report.last_edited_by is not None else None,
        last_edited_at=report.last_edited_at,
    )


def create_report(
    session: Session,
    small_group: SmallGroup,
    body: ReportInput,
    *,
    submitter_member_id: int,
    caller_is_scoped: bool,
    viewer: DraftViewer,
    today: date,
) -> tuple[SmallGroupReport, int | None]:
    """File a report, or start a draft with `body.status` (answers may be missing, report auto-save rule 4).
    Reports rule 5 applies to both: the caller's member is who started it, and who submitted it unless
    it's a draft. Also returns the id of the report submitted event it wrote, if any (for the fast
    path): only a submitted report, only while that switch is on."""
    is_draft = body.status == ReportStatus.DRAFT
    replaced = _validate_date(
        session,
        small_group,
        body.meeting_date,
        held=body.held,
        today=today,
        viewer=viewer,
        ignore_report_id=None,
        replaces_no_meeting=body.replaces_no_meeting and body.held,
        replaces_draft=body.replaces_draft and not body.held,
    )
    roster = _validated_roster(session, small_group, body, allow_unanswered=is_draft)
    if caller_is_scoped and not any(
        p.member_id == submitter_member_id and p.role != SmallGroupRole.MEMBER for p in roster
    ):
        raise NotGroupLeaderOnDateError
    items = (
        _new_items(session, body.sections or {}, previously_tagged={}, links=body.prayer_request_links)
        if body.held
        else []
    )
    _check_links(session, small_group.id, None, items)
    report = SmallGroupReport(
        small_group_id=small_group.id,
        meeting_date=body.meeting_date,
        held=body.held,
        not_held_reason=body.not_held_reason,
        address=body.address,
        status=body.status,
        submitted_by_member_id=None if is_draft else submitter_member_id,
        submitted_at=None if is_draft else func.now(),
        started_by_member_id=submitter_member_id,
        items=_item_models(items),
        attendances=[
            SmallGroupReportAttendance(
                member_id=a.member_id,
                guest_id=a.guest_id,
                attended_group=a.attended_group,
                attended_church=a.attended_church,
                observation=a.observation,
            )
            for a in body.attendances
        ],
    )
    if replaced is not None:
        # Flush the delete first: the unit of work would otherwise insert before deleting and
        # trip the (group, meeting date) unique constraint.
        session.delete(replaced)
        session.flush()
    session.add(report)
    event_id = _commit_report_or_raise_conflict(
        session, small_group.id, body.meeting_date, viewer, submitted=None if is_draft else report
    )
    return report, event_id


def _lock_for_write(session: Session, report: SmallGroupReport) -> None:
    """Lock the report's row and reload what a write decides on, so two writers can't both pass the
    version check that follows (report auto-save rule 9)."""
    try:
        session.refresh(
            report,
            attribute_names=[
                "status",
                "version",
                "submitted_by_member_id",
                "submitted_at",
                "last_edited_by_member_id",
                "last_edited_at",
            ],
            with_for_update=True,
        )
    except InvalidRequestError as exc:
        raise ReportGoneError from exc


def _version_conflict(session: Session, report: SmallGroupReport) -> ReportVersionConflictError:
    """Names the last writer. Submitting isn't an edit, so it leaves `last_edited_*` alone: when the
    submit came last, the submitter is who changed the report."""
    submit_was_last = report.submitted_at is not None and (
        report.last_edited_at is None or report.submitted_at > report.last_edited_at
    )
    member_id = report.submitted_by_member_id if submit_was_last else report.last_edited_by_member_id
    member = session.get(Member, member_id) if member_id is not None else None
    return ReportVersionConflictError(
        report.version,
        member_id,
        member.name if member is not None else None,
        report.submitted_at if submit_was_last else report.last_edited_at,
    )


def _mark_edited(report: SmallGroupReport, editor_member_id: int | None) -> None:
    report.version += 1
    report.last_edited_by_member_id = editor_member_id
    report.last_edited_at = func.now()


def update_report(
    session: Session,
    report: SmallGroupReport,
    body: ReportInput,
    *,
    version: int,
    editor_member_id: int | None,
    viewer: DraftViewer,
    sees_all_observations: bool,
    leads_group: bool,
    today: date,
) -> SmallGroupReport:
    """Replace the report's content (rule 6: `submitted_by_member_id` and `submitted_at` never change).

    A draft may have answers missing; a submitted report stays complete. Attendance rows are updated in
    place by person (member or guest) so stored observations survive. A caller who can't see
    observations (rule 9) can't change them either: theirs are ignored, stored ones kept.
    """
    if body.held != report.held or body.replaces_no_meeting:
        raise ReportKindChangeError
    _lock_for_write(session, report)
    if version != report.version:
        raise _version_conflict(session, report)
    _validate_date(
        session,
        report.small_group,
        body.meeting_date,
        held=body.held,
        today=today,
        viewer=viewer,
        ignore_report_id=report.id,
        replaces_no_meeting=False,
    )
    if not report.held:
        # A leader's own reason or date takes the report out of the church-wide week (church-wide no
        # meeting rule 9). The same values (the dialog re-sends the date) keep it linked.
        if body.not_held_reason != report.not_held_reason or body.meeting_date != report.meeting_date:
            report.no_meeting_week_id = None
        report.meeting_date = body.meeting_date
        report.not_held_reason = body.not_held_reason
        _mark_edited(report, editor_member_id)
        _commit_report_or_raise_conflict(session, report.small_group_id, body.meeting_date, viewer)
        return report
    _validated_roster(session, report.small_group, body, allow_unanswered=report.status == ReportStatus.DRAFT)
    items = _new_items(
        session,
        body.sections or {},
        previously_tagged=_tagged_by_section(session, report.id),
        links=body.prayer_request_links,
    )
    _check_links(session, report.small_group_id, report.id, items)
    may_edit_observations = observations_visible_to(
        sees_all_observations=sees_all_observations, leads_group=leads_group
    )
    # Items are replaced, not diffed. Flush the deletes first: the unit of work would otherwise insert
    # before deleting and trip the (report, section, position) unique constraint.
    report.items.clear()
    session.flush()
    report.items.extend(_item_models(items))
    report.meeting_date = body.meeting_date
    report.address = body.address
    sent = {person_key(a.member_id, a.guest_id): a for a in body.attendances}
    existing = {person_key(row.member_id, row.guest_id): row for row in report.attendances}
    for key, row in existing.items():
        if key not in sent:
            report.attendances.remove(row)  # delete-orphan removes the row
    for key, attendance in sent.items():
        row = existing.get(key)
        if row is None:
            report.attendances.append(
                SmallGroupReportAttendance(
                    member_id=attendance.member_id,
                    guest_id=attendance.guest_id,
                    attended_group=attendance.attended_group,
                    attended_church=attendance.attended_church,
                    observation=attendance.observation if may_edit_observations else None,
                )
            )
            continue
        row.attended_group = attendance.attended_group
        row.attended_church = attendance.attended_church
        if may_edit_observations:
            row.observation = attendance.observation
    _mark_edited(report, editor_member_id)

    def sync_prayer_requests() -> None:
        # Prayer requests rule 9: a submitted report's prayer items keep their requests in step. A draft
        # creates none (rule 6).
        if report.status == ReportStatus.SUBMITTED:
            member_id = editor_member_id if editor_member_id is not None else report.submitted_by_member_id
            if member_id is not None:
                sync_report_requests(session, report, member_id=member_id)

    _commit_report_or_raise_conflict(
        session, report.small_group_id, body.meeting_date, viewer, before_commit=sync_prayer_requests
    )
    return report


def submit_report(
    session: Session,
    report: SmallGroupReport,
    *,
    version: int,
    caller_member_id: int | None,
    caller_is_scoped: bool,
    before_submit: Callable[[Session, SmallGroupReport], object] | None = None,
) -> tuple[SmallGroupReport, int | None]:
    """Turn a draft into a submitted report, one way (report auto-save rule 5). The caller's member
    becomes the submitter, with the same checks as filing a report. Also returns the id of the report
    submitted event it wrote, if any (for the fast path). `before_submit` runs after those checks and
    before the status changes, in the same transaction and without committing: the care log's queued
    entries (care spec rule 68) become entries there; whatever it raises leaves the report a draft."""
    _lock_for_write(session, report)
    if report.status != ReportStatus.DRAFT:
        raise ReportAlreadySubmittedError
    if report.small_group.closed_at is not None:
        raise SmallGroupClosedError
    if version != report.version:
        raise _version_conflict(session, report)
    if caller_member_id is None:
        raise MemberRequiredToSubmitError
    roster = roster_on_date(session, report.small_group_id, report.meeting_date)
    if caller_is_scoped and not any(
        p.member_id == caller_member_id and p.role != SmallGroupRole.MEMBER for p in roster
    ):
        raise NotGroupLeaderOnDateError
    # The roster may have changed since the last save (rule 11): a report never goes out without the
    # people it should have, and the editor adds them when it reloads.
    keys = [person_key(a.member_id, a.guest_id) for a in report.attendances]
    if set(keys) != {p.key for p in roster}:
        raise AttendanceMismatchError
    if any(a.attended_group is None or a.attended_church is None for a in report.attendances):
        raise ReportIncompleteError
    if before_submit is not None:
        before_submit(session, report)
    report.status = ReportStatus.SUBMITTED
    report.submitted_by_member_id = caller_member_id
    report.submitted_at = func.now()
    report.version += 1
    event_id = _on_report_submitted(session, report)
    session.commit()
    return report, event_id


class _NewItem(NamedTuple):
    section: ReportSection
    text: str
    people: list[PersonKey]
    # The `prayerRequestId` the client sent (prayer requests rules 7, 9 and 10), checked by `_check_links`.
    prayer_request_id: int | None = None


def set_new_report_items(session: Session, report: SmallGroupReport, sections: SectionsInput) -> None:
    """Items of a report not saved yet, validated as a create validates them (the seed uses this)."""
    report.items = _item_models(_new_items(session, sections, previously_tagged={}))


def _new_items(
    session: Session,
    sections: SectionsInput,
    *,
    previously_tagged: Mapping[ReportSection, Collection[PersonKey]],
    links: Mapping[ReportSection, Sequence[int | None]] | None = None,
) -> list[_NewItem]:
    """A held report's items (report tags rules 2, 3 and 7).

    A person already tagged in the same section before the edit (`previously_tagged`) may stay
    tagged while inactive. `links` are the `prayerRequestId`s the client sent, in the order of
    `sections`; an item dropped for being empty takes its link with it.
    """
    items: list[_NewItem] = []
    for section in ReportSection:
        section_links = (links or {}).get(section, [])
        converted = [
            (*segments_to_text(segments), section_links[index] if index < len(section_links) else None)
            for index, segments in enumerate(sections.get(section, []))
        ]
        texts = [entry for entry in converted if entry[0]]  # empty items aren't saved
        if len(texts) > MAX_ITEMS_PER_SECTION:
            raise ReportItemsLimitError(section)
        for text, people, request_id in texts:
            if len(people) > MAX_TAGS_PER_ITEM:
                raise ReportItemsLimitError(section)
            if len(text) > MAX_ITEM_LENGTH:
                raise ReportItemTooLongError(section)
            items.append(_NewItem(section, text, people, request_id))
    tagged = {person for item in items for person in item.people}
    found = _tagged_people(session, tagged)
    if len(found) != len(tagged):
        raise UnknownTagError
    for item in items:
        for person in item.people:
            if found[person].inactive and person not in previously_tagged.get(item.section, ()):
                raise InactiveTagError(found[person].name)
    return items


def _tagged_people(session: Session, people: Collection[PersonKey]) -> dict[PersonKey, TaggedPersonRow]:
    """Those of `people` who exist, with their current name and whether inactive."""
    member_ids = frozenset(person_id for kind, person_id in people if kind == "member")
    guest_ids = frozenset(person_id for kind, person_id in people if kind == "guest")
    if not member_ids and not guest_ids:
        return {}
    rows = all_as(session, people_query(member_ids, guest_ids), TaggedPersonRow)
    return {(row.kind, row.id): row for row in rows}


def tagged_person_rows(session: Session, people: Collection[PersonKey]) -> dict[PersonKey, TaggedPersonRow]:
    """`_tagged_people` for other domains that tag people the way report items do (prayer requests)."""
    return _tagged_people(session, people)


def _tagged_by_section(session: Session, report_id: int) -> dict[ReportSection, set[PersonKey]]:
    tagged: dict[ReportSection, set[PersonKey]] = {}
    for row in session.execute(report_tagged_people_query(report_id)):
        tagged.setdefault(ReportSection(row.section), set()).add(person_key(row.member_id, row.guest_id))
    return tagged


def _check_links(session: Session, group_id: int, report_id: int | None, items: Sequence[_NewItem]) -> None:
    """Rules 9 and 10: the `prayerRequestId`s of a save (422 `prayer_request`)."""
    check_item_links(
        session,
        group_id=group_id,
        report_id=report_id,
        items=[(item.section, item.prayer_request_id) for item in items],
    )


def _item_models(items: Sequence[_NewItem]) -> list[SmallGroupReportItem]:
    """Rows for `items`, positioned from 0 inside each section in the order given."""
    next_position: dict[ReportSection, int] = {}
    models: list[SmallGroupReportItem] = []
    for item in items:
        position = next_position.get(item.section, 0)
        next_position[item.section] = position + 1
        models.append(
            SmallGroupReportItem(
                section=item.section,
                position=position,
                text=item.text,
                prayer_request_id=item.prayer_request_id,
                people=[
                    SmallGroupReportItemPerson(
                        member_id=person_id if kind == "member" else None,
                        guest_id=person_id if kind == "guest" else None,
                    )
                    for kind, person_id in item.people
                ],
            )
        )
    return models


def report_item_views(session: Session, report_ids: frozenset[int]) -> dict[int, list[ReportItemView]]:
    """The reports' items by report id, each section in order, with current names: two queries in all."""
    if not report_ids:
        return {}
    rows = all_as(session, report_items_query(report_ids), ReportItemRow)
    tagged = {person for row in rows for person in tagged_people(row.text)}
    names = {person: found.name for person, found in _tagged_people(session, tagged).items()}
    views: dict[int, list[ReportItemView]] = {}
    for row in rows:
        segments: list[Segment] = text_to_segments(row.text, names)
        views.setdefault(row.report_id, []).append(
            ReportItemView(row.id, ReportSection(row.section), segments, row.prayer_request_id)
        )
    return views


def search_taggable_people(session: Session, small_group: SmallGroup, text: str) -> list[TaggablePerson]:
    """People who may be tagged in this group's reports, matching `text` by name (rules 7, 8 and 10).

    Active members (any group or none) and guests, church-wide; people active in this group first.
    A closed group's reports are read-only, so nothing is found for it.
    """
    text = text.strip()
    if len(text) < TAG_SEARCH_MIN_LENGTH or small_group.closed_at is not None:
        return []
    rows = all_as(session, tag_search_query(text, small_group.id, limit=TAG_SEARCH_LIMIT), TagSearchRow)
    member_ids = frozenset(r.id for r in rows if r.kind == "member")
    guest_ids = frozenset(r.id for r in rows if r.kind == "guest")
    groups: dict[PersonKey, list[PersonGroup]] = {}
    if rows:
        for g in all_as(session, people_current_groups_query(member_ids, guest_ids), PersonGroupRow):
            groups.setdefault(person_key(g.member_id, g.guest_id), []).append(
                PersonGroup(g.id, g.name, g.audience, g.role)
            )
    return [
        TaggablePerson(
            person=(row.kind, row.id),
            name=row.name,
            in_this_group=row.in_this_group,
            groups=groups.get((row.kind, row.id), []),
            phone_last4=phone_last4(row.phone) if row.kind == "guest" else None,
        )
        for row in rows
    ]


def phone_last4(phone: str | None) -> str | None:
    digits = "".join(c for c in phone or "" if c.isdigit())
    return digits[-4:] if len(digits) >= 4 else None


def delete_report(
    session: Session,
    report: SmallGroupReport,
    *,
    before_delete: Callable[[Session, SmallGroupReport], object] | None = None,
    member_id: int | None = None,
) -> None:
    """Delete the report; its attendance rows go with it (rule 8: not when the group is closed).
    `before_delete` runs first, in the same transaction (care writes the `unlinked` events of the cares
    linked to it; this package can't import care). The report's prayer requests are deleted when
    nobody touched them and unlinked otherwise (prayer requests rule 9); `member_id` is who deletes."""
    if report.small_group.closed_at is not None:
        raise SmallGroupClosedError
    if before_delete is not None:
        before_delete(session, report)
    release_report_requests(session, report, member_id=member_id)
    session.delete(report)
    session.commit()


def _leadership_by_group(session: Session, group_ids: frozenset[int]) -> dict[int, list[LeadershipPeriod]]:
    leadership: dict[int, list[LeadershipPeriod]] = {}
    for period in all_as(session, leadership_periods_query(group_ids), LeadershipPeriod):
        leadership.setdefault(period.small_group_id, []).append(period)
    return leadership


def recent_meetings(
    session: Session,
    groups: Sequence[ReportGroupRow],
    start: date,
    end: date,
    leadership: dict[int, list[LeadershipPeriod]] | None = None,
) -> dict[int, list[RecentMeeting]]:
    """Rule 10's candidate meetings, per open group with a meeting day: newest first, every date in
    [start, end] that falls on that weekday and had a leader or co-leader that day, with the id of the
    report filed in its church week, any weekday (None = not filed); a held report beats a no meeting.
    Closed groups get none (they can't take a report, rule 8), nor do groups without a meeting day.
    `end` is the caller's "yesterday" at the latest: today never counts. Pass `leadership` (from
    `_leadership_by_group`) when the caller already loaded it.
    """
    candidates = [g for g in groups if g.closed_at is None and g.meeting_day is not None]
    meetings: dict[int, list[RecentMeeting]] = {g.id: [] for g in candidates}
    if not candidates or start > end:
        return meetings
    ids = frozenset(g.id for g in candidates)
    # A report anywhere in the church week (Sunday to Saturday) files that week's meeting, the same
    # test the groups dashboard uses (its rule 6), so look at whole weeks around [start, end].
    filed: dict[tuple[int, date], ReportDate] = {}
    for r in all_as(
        session,
        report_dates_query(ids, church_sunday(start), church_sunday(end) + timedelta(days=6)),
        ReportDate,
    ):
        key = (r.small_group_id, church_sunday(r.meeting_date))
        if key not in filed or (r.held and not filed[key].held):
            filed[key] = r
    if leadership is None:
        leadership = _leadership_by_group(session, ids)
    for group in candidates:
        day = start
        while day <= end:
            if day.isoweekday() == group.meeting_day and any(
                p.joined_at <= day and (p.left_at is None or p.left_at >= day)
                for p in leadership.get(group.id, [])
            ):
                report = filed.get((group.id, church_sunday(day)))
                meetings[group.id].append(
                    RecentMeeting(day, report.report_id if report else None, report.held if report else None)
                )
            day += timedelta(days=1)
        meetings[group.id].reverse()
    return meetings


def not_filed_dates(
    session: Session, groups: Sequence[ReportGroupRow], start: date, end: date
) -> dict[int, list[date]]:
    """Rule 10: `recent_meetings` without a report, as dates."""
    return {
        group_id: [m.date for m in meetings if m.report_id is None]
        for group_id, meetings in recent_meetings(session, groups, start, end).items()
    }


def list_reports(
    session: Session,
    *,
    only_group_ids: frozenset[int] | None,
    small_group_id: int | None,
    from_date: date,
    to_date: date,
    status: ReportListStatus,
    q: str | None,
    page: int,
    page_size: int,
    today: date,
    viewer: DraftViewer,
) -> ReportPage:
    """Filed reports, not-filed meetings and the drafts the caller sees, newest first, one page of them.

    A meeting with a draft the caller sees is that draft's row, not a not-filed row too. For anyone else
    it stays not filed, with a label (report auto-save rule 15). As with a filed report, a draft on any
    day of the church week counts for that week's meeting.

    `counts` ignore `status` (they feed the status filter); `total` is after it. `q` matches the group
    or, for filed reports and drafts, the submitter, who started it or a no meeting's reason, ignoring
    case and accents.
    """
    # Whole weeks: a meeting in range can have its draft on a day just outside it.
    all_drafts = all_as(
        session,
        draft_rows_query(
            only_group_ids,
            started_by_member_id=viewer.member_id,
            small_group_id=small_group_id,
            from_date=church_sunday(from_date),
            to_date=church_sunday(to_date) + timedelta(days=6),
        ),
        DraftRow,
    )
    seen_weeks: set[tuple[int, date]] = set()
    hidden_weeks: dict[tuple[int, date], str] = {}
    drafts: list[DraftRow] = []
    for draft in all_drafts:
        week = (draft.small_group_id, church_sunday(draft.meeting_date))
        if can_see_draft(draft, viewer):
            seen_weeks.add(week)
            if from_date <= draft.meeting_date <= to_date:
                drafts.append(draft)
        else:
            hidden_weeks[week] = draft.started_by_name
    filed = all_as(
        session,
        filed_reports_query(
            only_group_ids, small_group_id=small_group_id, from_date=from_date, to_date=to_date
        ),
        FiledReportRow,
    )
    groups = all_as(session, report_groups_query(only_group_ids, small_group_id), ReportGroupRow)
    missing = not_filed_dates(
        session,
        groups,
        max(from_date, today - timedelta(days=NOT_FILED_WINDOW_DAYS)),
        min(to_date, today - timedelta(days=1)),
    )
    not_filed = [
        NotFiledMeeting(
            g.id,
            g.name,
            g.audience,
            g.closed_at,
            day,
            has_draft=(g.id, church_sunday(day)) in hidden_weeks,
            draft_started_by_name=hidden_weeks.get((g.id, church_sunday(day))),
        )
        for g in groups
        for day in missing.get(g.id, [])
        if (g.id, church_sunday(day)) not in seen_weeks
    ]
    if q is not None and q.strip():
        needle = fold(q.strip())
        filed = [
            r
            for r in filed
            if needle in fold(r.small_group_name)
            or needle in fold(r.submitted_by_name)
            or needle in fold(r.not_held_reason or "")
        ]
        not_filed = [m for m in not_filed if needle in fold(m.small_group_name)]
        drafts = [
            d for d in drafts if needle in fold(d.small_group_name) or needle in fold(d.started_by_name)
        ]
    held = [r for r in filed if r.held]
    not_held = [r for r in filed if not r.held]
    counts = ReportCounts(
        all=len(filed) + len(not_filed) + len(drafts),
        filed=len(held),
        not_held=len(not_held),
        not_filed=len(not_filed),
        draft=len(drafts),
    )
    items: list[FiledReportRow | NotFiledMeeting | DraftRow] = []
    if status in ("all", "filed"):
        items.extend(held)
    if status in ("all", "notHeld"):
        items.extend(not_held)
    if status in ("all", "notFiled"):
        items.extend(not_filed)
    if status in ("all", "draft"):
        items.extend(drafts)
    # Two stable passes: group name ascending inside each date, newest date first.
    items.sort(key=lambda item: item.small_group_name.casefold())
    items.sort(key=lambda item: item.meeting_date, reverse=True)
    start = (page - 1) * page_size
    return ReportPage(items=items[start : start + page_size], counts=counts, total=len(items))


def get_report_summary(
    session: Session,
    *,
    only_group_ids: frozenset[int] | None,
    member_id: int | None,
    today: date,
    viewer: DraftViewer,
) -> list[GroupReportSummary]:
    """Per open group in scope: newest report, rule 10's recent meetings, whether anyone leads today and
    the newest draft the caller sees.

    `role` is the caller's current role in the group for scoped callers (pass `only_group_ids`); full
    callers get None.
    """
    if only_group_ids is not None and not only_group_ids:
        return []
    groups = [
        g for g in all_as(session, report_groups_query(only_group_ids), ReportGroupRow) if g.closed_at is None
    ]
    if not groups:
        return []
    ids = frozenset(g.id for g in groups)
    latest = {
        r.small_group_id: r
        for r in all_as(
            session, filed_reports_query(None, report_ids=latest_report_ids_query(ids)), FiledReportRow
        )
    }
    roles: dict[int, SmallGroupRole] = {}
    if only_group_ids is not None and member_id is not None:
        roles = {
            r.small_group_id: r.role
            for r in all_as(session, member_active_roles_query(member_id, ids), GroupRole)
        }
    leadership = _leadership_by_group(session, ids)
    meetings = recent_meetings(
        session, groups, today - timedelta(days=NOT_FILED_WINDOW_DAYS), today - timedelta(days=1), leadership
    )
    drafts: dict[int, DraftRow] = {}
    for draft in all_as(session, draft_rows_query(ids), DraftRow):  # Newest first: keep each group's first.
        if can_see_draft(draft, viewer):
            drafts.setdefault(draft.small_group_id, draft)
    return [
        GroupReportSummary(
            group=g,
            role=roles.get(g.id),
            last_report=latest.get(g.id),
            not_filed_dates=[m.date for m in meetings.get(g.id, []) if m.report_id is None],
            has_leader=any(p.left_at is None for p in leadership.get(g.id, [])),
            recent_meetings=meetings.get(g.id, []),
            draft=drafts.get(g.id),
        )
        for g in groups
    ]


def get_report_week(session: Session, *, day: date, today: date) -> ReportWeek:
    """Every open group's status for the Sunday-to-Saturday week containing `day` (dashboard rule 6).

    Next week is the latest one (church-wide no meeting rule 11), so it can be marked; a later week is
    refused. Only counts of observations are read (rule 9), so the caller must be a full role.
    """
    week_start, week_end, is_current_week = _week_bounds(day, today, weeks_ahead=1)
    no_meeting_week = first_as(session, no_meeting_week_query(week_start=week_start), NoMeetingWeekRow)
    groups = _open_report_groups(session, None)
    if not groups:
        return ReportWeek(week_start, week_end, today, is_current_week, [], no_meeting_week)
    ids = frozenset(g.id for g in groups)
    leaders = _active_leaders_by_group(session, ids)
    with_draft = set(session.scalars(group_ids_with_draft_query(ids, week_start, week_end)))
    return ReportWeek(
        week_start=week_start,
        week_end=week_end,
        today=today,
        is_current_week=is_current_week,
        groups=[
            # A draft doesn't change the status (rule 15): the row only gains the label.
            g._replace(has_draft=g.group.id in with_draft and g.status in ("notFiled", "today"))
            for g in _week_groups(session, groups, week_start, today, leaders)
        ],
        no_meeting_week=no_meeting_week,
    )


def get_report_shared(
    session: Session, *, day: date, today: date, only_group_ids: frozenset[int] | None
) -> ReportShared:
    """The items of every held report in the week containing `day`, for the open groups
    in scope, and the groups still to report (prayer & follow-up rules 5-11). Unlike
    `get_report_week`, the current week is the latest (church-wide no meeting rule 11)."""
    week_start, week_end, is_current_week = _week_bounds(day, today)
    groups = _open_report_groups(session, only_group_ids)
    if not groups:
        return ReportShared(week_start, week_end, today, is_current_week, [], [])
    ids = frozenset(g.id for g in groups)
    leaders = _active_leaders_by_group(session, ids)
    rows = all_as(session, shared_reports_query(ids, week_start, week_end), SharedReportRow)
    # One items query and one names query for the whole week.
    items = report_item_views(session, frozenset(r.report_id for r in rows))
    entries: list[SharedEntry] = []
    for r in rows:
        report_items = items.get(r.report_id, [])
        entries.append(
            SharedEntry(
                report_id=r.report_id,
                meeting_date=r.meeting_date,
                small_group_id=r.small_group_id,
                small_group_name=r.small_group_name,
                small_group_audience=r.small_group_audience,
                leaders=leaders.get(r.small_group_id, []),
                items=report_items,
            )
        )
    still_to_report: list[StillToReport] = []
    for g in _week_groups(session, groups, week_start, today, leaders):
        match g.status:
            # These statuses always have the week's meeting date.
            case "notFiled" | "today" | "upcoming" if g.meeting_date is not None:
                still_to_report.append(StillToReport(g.group, g.status, g.meeting_date))
    # Rule 11, in the week view's order. Groups come by name and the sort is stable.
    still_to_report.sort(key=lambda g: ("notFiled", "today", "upcoming").index(g.status))
    return ReportShared(week_start, week_end, today, is_current_week, entries, still_to_report)


def mark_no_meeting_week(
    session: Session, *, day: date, reason: str | None, member_id: int, today: date
) -> NoMeetingWeekMark:
    """Mark the church week containing `day` as no meeting for every open group (church-wide no
    meeting rules 4-6): the current week, next week or a past one.

    Each open group with a meeting day and no report dated in the week gets a no meeting on its
    meeting day, linked to the week's row. Marking a week again marks the groups still empty and keeps
    the row's reason. A lost race (a leader filing the same date, another caller creating the week) is
    retried once from the start.
    """
    week_start, week_end, _ = _week_bounds(day, today, weeks_ahead=1)
    try:
        return _mark_no_meeting_week(session, week_start, week_end, reason=reason, member_id=member_id)
    except IntegrityError:
        session.rollback()
    return _mark_no_meeting_week(session, week_start, week_end, reason=reason, member_id=member_id)


def update_no_meeting_week_reason(session: Session, week_id: int, reason: str | None) -> NoMeetingWeekRow:
    """Set the week's reason and the reason of every report still linked to it (church-wide no
    meeting rule 8). A report a leader edited is no longer linked and keeps its own."""
    week = session.get(SmallGroupNoMeetingWeek, week_id)
    if week is None:
        raise NoMeetingWeekNotFoundError(week_id)
    week.reason = reason
    week.updated_at = func.now()
    session.execute(
        update(SmallGroupReport)
        .where(SmallGroupReport.no_meeting_week_id == week_id)
        .values(not_held_reason=reason, version=SmallGroupReport.version + 1)
    )
    session.commit()
    row = first_as(session, no_meeting_week_query(week_id=week_id), NoMeetingWeekRow)
    if row is None:
        raise NoMeetingWeekNotFoundError(week_id)
    return row


def delete_no_meeting_week(session: Session, week_id: int) -> None:
    """Undo (church-wide no meeting rule 10): delete the reports still linked, then the week.

    Not through `delete_report`: groups closed since lose their mark too. A no meeting has no
    attendance or items, and its conversations go with it (ON DELETE CASCADE).
    """
    week = session.get(SmallGroupNoMeetingWeek, week_id)
    if week is None:
        raise NoMeetingWeekNotFoundError(week_id)
    session.execute(delete(SmallGroupReport).where(SmallGroupReport.no_meeting_week_id == week_id))
    session.delete(week)
    session.commit()


def _mark_no_meeting_week(
    session: Session, week_start: date, week_end: date, *, reason: str | None, member_id: int
) -> NoMeetingWeekMark:
    week = session.scalars(
        select(SmallGroupNoMeetingWeek).where(SmallGroupNoMeetingWeek.week_start == week_start)
    ).one_or_none()
    created = week is None
    if week is None:
        week = SmallGroupNoMeetingWeek(week_start=week_start, reason=reason, created_by_member_id=member_id)
        session.add(week)
        session.flush()
    groups = _open_report_groups(session, None)
    with_day = [g for g in groups if g.meeting_day is not None]
    reported = (
        set(
            session.scalars(
                reported_group_ids_in_week_query(frozenset(g.id for g in with_day), week_start, week_end)
            )
        )
        if with_day
        else set()
    )
    to_mark = [g for g in with_day if g.id not in reported]
    session.add_all(
        SmallGroupReport(
            small_group_id=g.id,
            meeting_date=_meeting_date_in_week(week_start, g.meeting_day),
            held=False,
            not_held_reason=week.reason,
            submitted_by_member_id=member_id,
            submitted_at=func.now(),
            started_by_member_id=member_id,
            no_meeting_week_id=week.id,
        )
        for g in to_mark
    )
    session.commit()
    row = first_as(session, no_meeting_week_query(week_id=week.id), NoMeetingWeekRow)
    if row is None:
        raise ValueError("the no meeting week was just committed")
    return NoMeetingWeekMark(
        week=row,
        created=created,
        marked=len(to_mark),
        skipped_reported=len(reported),
        skipped_no_meeting_day=len(groups) - len(with_day),
    )


def _meeting_date_in_week(week_start: date, meeting_day: int | None) -> date | None:
    """The week's date on `meeting_day`, or None without one. The week starts on Sunday and
    `meeting_day` is ISO (Mon 1 .. Sun 7): Sunday (7) is day 0."""
    return week_start + timedelta(days=meeting_day % 7) if meeting_day is not None else None


def _week_bounds(day: date, today: date, *, weeks_ahead: int = 0) -> tuple[date, date, bool]:
    """Start, end and "is the current week" of the church week containing `day`; a week more than
    `weeks_ahead` weeks after the current one raises `FutureWeekError`."""
    week_start = church_sunday(day)
    current_week_start = church_sunday(today)
    if week_start > current_week_start + timedelta(weeks=weeks_ahead):
        raise FutureWeekError
    return week_start, week_start + timedelta(days=6), week_start == current_week_start


def _open_report_groups(session: Session, only_group_ids: frozenset[int] | None) -> list[ReportGroupRow]:
    """Groups open today, all or only `only_group_ids`, by name."""
    if only_group_ids is not None and not only_group_ids:
        return []
    return [
        g for g in all_as(session, report_groups_query(only_group_ids), ReportGroupRow) if g.closed_at is None
    ]


def _active_leaders_by_group(session: Session, group_ids: frozenset[int]) -> dict[int, list[WeekLeader]]:
    """Each group's leaders today: the leader first, then co-leaders by name."""
    leaders: dict[int, list[WeekLeader]] = {}
    for row in all_as(session, active_leaders_query(group_ids), ActiveLeaderRow):
        leaders.setdefault(row.small_group_id, []).append(
            WeekLeader(row.member_id, row.member_name, row.role)
        )
    return leaders


def _week_groups(
    session: Session,
    groups: Sequence[ReportGroupRow],
    week_start: date,
    today: date,
    leaders: dict[int, list[WeekLeader]],
) -> list[WeekGroup]:
    """Each group's week status (dashboard rule 6), in the order of `groups`."""
    ids = frozenset(g.id for g in groups)
    reports: dict[int, list[WeekReportRow]] = {}
    for report in all_as(
        session, week_reports_query(ids, week_start, week_start + timedelta(days=6)), WeekReportRow
    ):
        reports.setdefault(report.small_group_id, []).append(report)
    leadership = _leadership_by_group(session, ids)
    return [
        _week_group(
            g, week_start, today, reports.get(g.id, []), leaders.get(g.id, []), leadership.get(g.id, [])
        )
        for g in groups
    ]


def _week_group(
    group: ReportGroupRow,
    week_start: date,
    today: date,
    reports: list[WeekReportRow],
    leaders: list[WeekLeader],
    leadership: list[LeadershipPeriod],
) -> WeekGroup:
    meeting_date = _meeting_date_in_week(week_start, group.meeting_day)
    status: WeekStatus
    if any(r.held for r in reports):
        status = "submitted"
    elif reports:
        status = "notHeld"
    elif meeting_date is None:
        status = "noMeetingDay"
    else:
        # Same per-date test as rule 10, but a meeting still ahead is judged by who leads today.
        check = min(meeting_date, today)
        if not any(p.joined_at <= check and (p.left_at is None or p.left_at >= check) for p in leadership):
            status = "noLeader"
        elif meeting_date < today:
            status = "notFiled"
        elif meeting_date == today:
            status = "today"
        else:
            status = "upcoming"
    # Meetings first, then no meetings; stable, so each keeps its newest-first order.
    reports = sorted(reports, key=lambda r: not r.held)
    return WeekGroup(group=group, leaders=leaders, status=status, meeting_date=meeting_date, reports=reports)


def _last_no_meeting_date(today: date) -> date:
    """The latest date a no meeting may have: the Saturday of next week (church-wide no meeting rule 7)."""
    return church_sunday(today) + timedelta(days=13)


def _validate_date(
    session: Session,
    small_group: SmallGroup,
    meeting_date: date,
    *,
    held: bool,
    today: date,
    viewer: DraftViewer,
    ignore_report_id: int | None,
    replaces_no_meeting: bool,
    replaces_draft: bool = False,
) -> SmallGroupReport | None:
    """Rules 1, 2 and 8 for a create or edit (closed, future, duplicate, in that order).

    A held report is dated today or earlier, a no meeting up to the end of next week. Returns what the
    new report replaces, or None: a no meeting (rule 13.5) or a draft the caller can see (report
    auto-save rule 18). A submitted held report is never replaced.
    """
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    if meeting_date > (today if held else _last_no_meeting_date(today)):
        raise FutureMeetingDateError
    existing = first_as(session, report_on_date_query(small_group.id, meeting_date), ReportOnDate)
    if existing is None or existing.id == ignore_report_id:
        return None
    is_draft = existing.status == ReportStatus.DRAFT
    if (replaces_no_meeting and not existing.held) or (
        replaces_draft and is_draft and can_see_draft(existing, viewer)
    ):
        return session.get(SmallGroupReport, existing.id)
    raise _date_taken(existing, viewer)


def _date_taken(existing: ReportOnDate, viewer: DraftViewer) -> Exception:
    """Someone else's draft stays hidden (report auto-save rule 17): no id, only that it is in progress."""
    if existing.status == ReportStatus.DRAFT and not can_see_draft(existing, viewer):
        return DraftInProgressError(existing.started_by_name)
    return ReportAlreadyExistsError(existing.id, existing.held)


def _validated_roster(
    session: Session, small_group: SmallGroup, body: ReportInput, *, allow_unanswered: bool = False
) -> list[RosterPerson]:
    """Rule 3 for a held report; a no meeting has no attendance. Returns the roster on the meeting date.
    Only a draft may have answers missing (report auto-save rule 4)."""
    roster = roster_on_date(session, small_group.id, body.meeting_date)
    if not body.held:
        return roster
    sent_keys = [person_key(a.member_id, a.guest_id) for a in body.attendances]
    # Exactly one row per person on the roster, members and guests together: no missing, extra or
    # repeated people.
    if len(sent_keys) != len(set(sent_keys)) or set(sent_keys) != {p.key for p in roster}:
        raise AttendanceMismatchError
    if not allow_unanswered and any(
        a.attended_group is None or a.attended_church is None for a in body.attendances
    ):
        raise ReportIncompleteError
    return roster


def _add_submitted_event(session: Session, report: SmallGroupReport) -> int | None:
    """Report submitted emails: the outbox row for a report that just became submitted, in the same
    transaction, only while REPORT_SUBMITTED_EMAILS_ENABLED is on (spec rules 1 and 11). Returns its
    id. Church-wide no meetings never come through here (rule 3)."""
    if not notification_settings.report_submitted_emails_enabled:
        return None
    session.flush()  # the report's id, and its `submitted_at` (set to now()) read back
    if report.submitted_at is None:
        raise ValueError("the report was just submitted")
    event = report_submitted_event(report, report.submitted_at)
    session.add(event)
    session.flush()  # event.id, for the fast path
    return event.id


def _on_report_submitted(session: Session, report: SmallGroupReport) -> int | None:
    """What a report becoming submitted does in its own transaction: creates the prayer requests of its
    prayer items (prayer requests rules 5 and 6), clears the reminder entries it completes
    (notifications spec, rule 14, while the in-app list is on), then writes the submitted event.
    Returns the event's id, if one was written."""
    if report.held and report.submitted_by_member_id is not None:
        sync_report_requests(session, report, member_id=report.submitted_by_member_id)
    if notification_settings.in_app_notifications_enabled:
        clear_reminder_entries(session, report.small_group_id, church_sunday(report.meeting_date))
    return _add_submitted_event(session, report)


def _commit_report_or_raise_conflict(
    session: Session,
    small_group_id: int,
    meeting_date: date,
    viewer: DraftViewer,
    *,
    submitted: SmallGroupReport | None = None,
    before_commit: Callable[[], object] | None = None,
) -> int | None:
    """Commit, mapping a lost race on (group, meeting date) to the same error as the check. With
    `submitted` (a report filed straight as submitted), its submitted event goes in the same
    transaction; its flush is inside the `try`, since that's where the race can show. `before_commit`
    runs in the same `try` for the same reason (the prayer requests' sync flushes). Returns the
    event's id, if one was written."""
    try:
        event_id = _on_report_submitted(session, submitted) if submitted is not None else None
        if before_commit is not None:
            before_commit()
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if "uq_small_group_reports_small_group_id" in str(exc.orig):
            existing = first_as(session, report_on_date_query(small_group_id, meeting_date), ReportOnDate)
            if existing is not None:
                raise _date_taken(existing, viewer) from exc
        raise
    return event_id


def create_small_group(
    session: Session,
    *,
    name: str,
    meeting_address: str | None,
    meeting_day: int | None,
    audience: GroupAudience = GroupAudience.MEMBERS,
) -> SmallGroup:
    small_group = SmallGroup(
        name=name, meeting_address=meeting_address, meeting_day=meeting_day, audience=audience
    )
    session.add(small_group)
    session.commit()
    return small_group


def update_small_group(session: Session, small_group: SmallGroup, changes: dict[str, object]) -> SmallGroup:
    """Apply only the given fields (the ones the client actually sent) and commit."""
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    for field, value in changes.items():
        setattr(small_group, field, value)
    session.commit()
    return small_group


def group_draft_count(session: Session, small_group_id: int) -> int:
    """How many drafts closing the group would discard."""
    return session.scalar(group_drafts_count_query(small_group_id)) or 0


def set_small_group_roster_order(
    session: Session, small_group: SmallGroup, people: Sequence[PersonKey]
) -> None:
    """Replace `small_group`'s custom roster positions in one transaction (group-member-order spec)."""
    session.refresh(small_group, with_for_update=True)
    if small_group.closed_at is not None:
        session.rollback()
        raise SmallGroupClosedError
    member_ids = session.scalars(
        select(SmallGroupMember.member_id).where(
            SmallGroupMember.small_group_id == small_group.id,
            SmallGroupMember.member_id.is_not(None),
            SmallGroupMember.left_at.is_(None),
        )
    ).all()
    guest_ids = (
        session.scalars(
            select(SmallGroupMember.guest_id).where(
                SmallGroupMember.small_group_id == small_group.id,
                SmallGroupMember.guest_id.is_not(None),
                SmallGroupMember.left_at.is_(None),
            )
        ).all()
        if small_group.audience == GroupAudience.GUESTS
        else []
    )
    active: set[PersonKey] = {("member", mid) for mid in member_ids if mid is not None} | {
        ("guest", gid) for gid in guest_ids if gid is not None
    }
    if len(people) != len(set(people)) or set(people) != active:
        session.rollback()
        raise RosterChangedError
    session.execute(
        delete(SmallGroupRosterPosition).where(SmallGroupRosterPosition.small_group_id == small_group.id)
    )
    for position, (person_type, person_id) in enumerate(people):
        session.add(
            SmallGroupRosterPosition(
                small_group_id=small_group.id,
                member_id=person_id if person_type == "member" else None,
                guest_id=person_id if person_type == "guest" else None,
                position=position,
            )
        )
    session.commit()


def close_small_group(session: Session, small_group: SmallGroup, closed_at: date) -> ClosedGroup:
    """Close the group, discard its drafts (report auto-save rule 19) and end every active membership on
    the same date, keeping the history."""
    if small_group.closed_at is not None:
        raise SmallGroupAlreadyClosedError
    small_group.closed_at = closed_at
    drafts = session.scalars(group_drafts_query(small_group.id)).all()
    for draft in drafts:  # Through the ORM: attendance rows go by its cascade, not the database's.
        session.delete(draft)
    session.execute(
        update(SmallGroupMember)
        .where(SmallGroupMember.small_group_id == small_group.id, SmallGroupMember.left_at.is_(None))
        # greatest() keeps the left_after_joined check satisfied for a not-yet-started membership.
        .values(left_at=func.greatest(SmallGroupMember.joined_at, closed_at))
    )
    session.commit()
    return ClosedGroup(small_group, len(drafts))


def add_small_group_member(
    session: Session,
    small_group: SmallGroup,
    *,
    member_id: int,
    role: SmallGroupRole,
    today: date,
    joined_at: date | None = None,
) -> None:
    """Add the member from `joined_at` (default today); a past date backfills migrated data."""
    joined_at = joined_at or today
    if joined_at > today:
        raise JoinedInFutureError
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    _ensure_member_active(session, member_id)
    if get_active_membership(session, small_group.id, member_id) is not None:
        raise MemberAlreadyInGroupError
    if _overlaps_past_period(session, small_group.id, member_id, joined_at):
        raise MembershipOverlapError
    _ensure_leader_slot_free(session, small_group.id, role)
    _add_membership(session, small_group, member_id, role, joined_at)
    _commit_or_raise_conflict(session)


def change_small_group_member_role(
    session: Session, small_group: SmallGroup, *, member_id: int, role: SmallGroupRole, today: date
) -> None:
    """Change the role by closing the current period and opening a new one (kept as history)."""
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    member = session.get(Member, member_id)
    if member is not None and member.status == MemberStatus.INACTIVE:
        raise MemberInactiveError
    membership = get_active_membership(session, small_group.id, member_id)
    if membership is None:
        raise ActiveMembershipNotFoundError
    if membership.role == role:
        return
    _ensure_leader_slot_free(session, small_group.id, role)
    _apply_role_change(session, membership, role, today)
    _commit_or_raise_conflict(session)


def set_small_group_leader(session: Session, small_group: SmallGroup, *, member_id: int, today: date) -> None:
    """Make the member the leader in one transaction, demoting any current leader to co-leader."""
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    _ensure_member_active(session, member_id)
    current_leader = session.scalars(
        select(SmallGroupMember).where(
            SmallGroupMember.small_group_id == small_group.id,
            SmallGroupMember.role == SmallGroupRole.LEADER,
            SmallGroupMember.left_at.is_(None),
        )
    ).one_or_none()
    if current_leader is not None:
        if current_leader.member_id == member_id:
            return
        _apply_role_change(session, current_leader, SmallGroupRole.CO_LEADER, today)
        # Flush the demotion before the promotion so the active-leader index never sees two.
        session.flush()
    membership = get_active_membership(session, small_group.id, member_id)
    if membership is None:
        _add_membership(session, small_group, member_id, SmallGroupRole.LEADER, today)
    else:
        _apply_role_change(session, membership, SmallGroupRole.LEADER, today)
    _commit_or_raise_conflict(session)


def remove_small_group_member(
    session: Session,
    small_group: SmallGroup,
    *,
    member_id: int,
    today: date,
    left_reason: LeftReason | None = None,
) -> None:
    """End the member's current period; the row stays as history."""
    membership = get_active_membership(session, small_group.id, member_id)
    if membership is None:
        raise ActiveMembershipNotFoundError
    membership.left_at = today
    membership.left_reason = left_reason
    delete_roster_position(session, small_group.id, member_id=member_id)
    session.commit()


def add_guest_to_group(
    session: Session,
    small_group: SmallGroup,
    *,
    guest_id: int | None,
    new_guest: NewGuest | None,
    joined_at: date | None,
    move_from_other_group: bool,
    created_by_member_id: int | None,
    today: date,
    reactivation: GuestReactivation | None = None,
) -> int:
    """Add an existing guest (`guest_id`) or a new one (`new_guest`; exactly one) from `joined_at`
    (default today, never later; a past date lets the report form pass the meeting date). Returns the
    guest's id.

    A guest active in another guest group is refused with `GuestInAnotherGroupError` (naming that
    group) unless `move_from_other_group`; then the old period ends and the new one starts in one
    transaction (rule 7). The old period ends the day before `joined_at` (the roster counts the end
    date as a day in the group); if it started on `joined_at` itself it ends that same day, since a
    period never ends before it starts. One that started *after* `joined_at` is an overlap, not a
    move. A period that ended on `joined_at` isn't an overlap, so a guest removed or marked inactive
    today can rejoin today. A new guest is created in the same transaction.

    An inactive guest is refused with `GuestInactiveError` unless `reactivation` is given; then they are
    reactivated and join in one transaction, the status change dated today whatever `joined_at` is
    (inactive-guests rule 6). `reactivation` is ignored for an active guest, so a stale page doesn't fail.
    """
    joined_at = joined_at or today
    if joined_at > today:
        raise JoinedInFutureError
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    if small_group.audience != GroupAudience.GUESTS:
        raise NotGuestGroupError

    if guest_id is not None:
        guest = session.get(Guest, guest_id)
        if guest is None:
            raise GuestNotFoundError
        # Lock the row, so a deactivation can't slip in and leave an inactive guest in a group.
        session.refresh(guest, with_for_update=True)
        inactive = guest.status == GuestStatus.INACTIVE
        if inactive and reactivation is None:
            raise GuestInactiveError
        _check_guest_can_join(
            session, small_group, guest_id, joined_at, move_from_other_group=move_from_other_group
        )
        if inactive and reactivation is not None:
            apply_reactivation(session, guest, reactivation, today=today)
    elif new_guest is not None:
        guest_id = add_guest(
            session, new_guest, created_by_member_id=created_by_member_id, default_first_visit=joined_at
        ).id
    else:
        raise ValueError("guest_id or new_guest is required")

    session.add(SmallGroupMember.for_group(small_group, guest_id=guest_id, joined_at=joined_at))
    try:
        _commit_or_raise_conflict(session)
    except GuestAlreadyInGroupError:
        # Lost a race on the active-guest index: say which group won, as the up-front check would.
        current = session.execute(active_guest_period_query(guest_id)).one_or_none()
        if current is not None and current[0].small_group_id != small_group.id:
            period, group_name = current
            raise GuestInAnotherGroupError(
                OtherGroup(period.small_group_id, group_name, period.joined_at)
            ) from None
        raise
    return guest_id


def _check_guest_can_join(
    session: Session, small_group: SmallGroup, guest_id: int, joined_at: date, *, move_from_other_group: bool
) -> None:
    """Rule 7 for an existing guest; with a move, ends the other period (flushed, not committed)."""
    current = session.execute(active_guest_period_query(guest_id)).one_or_none()
    moving: SmallGroupMember | None = None
    if current is not None:
        period, group_name = current
        if period.small_group_id == small_group.id:
            raise GuestAlreadyInGroupError
        if not move_from_other_group:
            raise GuestInAnotherGroupError(OtherGroup(period.small_group_id, group_name, period.joined_at))
        if period.joined_at > joined_at:
            raise GuestPeriodOverlapError
        moving = period
    # Earlier closed periods (this group or any other) can't end after the join date. Ending on it is
    # fine: `left_at` is the day they left, so without this a guest removed or marked inactive by
    # mistake couldn't rejoin until tomorrow. The roster picks one period per person, so two on one
    # date in a group are safe (`roster_on_date`).
    earlier_end = session.scalars(
        select(func.max(SmallGroupMember.left_at)).where(
            SmallGroupMember.guest_id == guest_id,
            SmallGroupMember.left_at.is_not(None),
            SmallGroupMember.id != (moving.id if moving is not None else None),
        )
    ).one()
    if earlier_end is not None and earlier_end > joined_at:
        raise GuestPeriodOverlapError
    if moving is not None:
        moving.left_at = max(joined_at - timedelta(days=1), moving.joined_at)
        moving.left_reason = LeftReason.MOVED_GROUP
        delete_roster_position(session, moving.small_group_id, guest_id=guest_id)
        # Close the old period before the new one is inserted, or the partial unique index on
        # active guest periods would see two.
        session.flush()


def remove_guest_from_group(
    session: Session,
    small_group: SmallGroup,
    *,
    guest_id: int,
    left_reason: LeftReason | None,
    left_at: date | None,
    today: date,
) -> None:
    """End the guest's current period in the group on `left_at` (default today); the row stays as history.

    `left_at` may be earlier (the report form ends it on the meeting date, so that report keeps the
    guest's row) but never before the period started or before the group's latest report that has an
    attendance row for the guest, so filed reports stay complete.
    """
    if small_group.closed_at is not None:
        raise SmallGroupClosedError
    left_at = left_at or today
    if left_at > today:
        raise LeftInFutureError
    membership = session.scalars(
        select(SmallGroupMember).where(
            SmallGroupMember.small_group_id == small_group.id,
            SmallGroupMember.guest_id == guest_id,
            SmallGroupMember.left_at.is_(None),
        )
    ).one_or_none()
    if membership is None:
        raise ActiveMembershipNotFoundError
    last_report_date = session.scalar(latest_guest_report_date_query(small_group.id, guest_id))
    if left_at < membership.joined_at or (last_report_date is not None and left_at < last_report_date):
        raise LeftTooEarlyError
    end_guest_period(membership, left_at=left_at, left_reason=left_reason)
    delete_roster_position(session, small_group.id, guest_id=guest_id)
    session.commit()


def _ensure_member_active(session: Session, member_id: int) -> None:
    """The member exists and is active: an inactive one can't join a group or become its leader (rule 11)."""
    member = session.get(Member, member_id)
    if member is None:
        raise MemberNotFoundError
    if member.status == MemberStatus.INACTIVE:
        raise MemberInactiveError


def _add_membership(
    session: Session, small_group: SmallGroup, member_id: int, role: SmallGroupRole, joined_at: date
) -> None:
    session.add(SmallGroupMember.for_group(small_group, member_id=member_id, role=role, joined_at=joined_at))


def _apply_role_change(
    session: Session, membership: SmallGroupMember, role: SmallGroupRole, today: date
) -> None:
    """Change an active membership's role, keeping history. Doesn't commit."""
    if membership.joined_at == today:
        # Started today: a closed zero-length period would be noise, so correct it in place.
        membership.role = role
        return
    membership.left_at = today
    # Inserts run before updates in a flush, so close the old period first or the partial
    # unique indexes (one active row per member/leader) would see both as active.
    session.flush()
    # Guests are always plain participants, so only members change role.
    if membership.member_id is None:
        raise ValueError("only members change role")
    _add_membership(session, membership.small_group, membership.member_id, role, today)


def get_active_membership(session: Session, small_group_id: int, member_id: int) -> SmallGroupMember | None:
    """The member's open period in the group, if any."""
    return session.scalars(
        select(SmallGroupMember).where(
            SmallGroupMember.small_group_id == small_group_id,
            SmallGroupMember.member_id == member_id,
            SmallGroupMember.left_at.is_(None),
        )
    ).one_or_none()


def _overlaps_past_period(session: Session, small_group_id: int, member_id: int, joined_at: date) -> bool:
    """True if the member's closed history in the group extends past `joined_at`."""
    return (
        session.scalars(
            select(SmallGroupMember.id).where(
                SmallGroupMember.small_group_id == small_group_id,
                SmallGroupMember.member_id == member_id,
                SmallGroupMember.left_at > joined_at,
            )
        ).first()
        is not None
    )


def _ensure_leader_slot_free(session: Session, small_group_id: int, role: SmallGroupRole) -> None:
    if role != SmallGroupRole.LEADER:
        return
    leader = session.scalars(
        select(SmallGroupMember.id).where(
            SmallGroupMember.small_group_id == small_group_id,
            SmallGroupMember.role == SmallGroupRole.LEADER,
            SmallGroupMember.left_at.is_(None),
        )
    ).first()
    if leader is not None:
        raise LeaderAlreadyExistsError


def _commit_or_raise_conflict(session: Session) -> None:
    """Commit, mapping a lost race on the partial unique indexes to the same errors as the checks."""
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        message = str(exc.orig)
        # Check the longer index names first: "uq_small_group_members_active" is a prefix of both.
        if "uq_small_group_members_active_leader" in message:
            raise LeaderAlreadyExistsError from exc
        if "uq_small_group_members_active_guest" in message:
            raise GuestAlreadyInGroupError from exc
        if "uq_small_group_members_active" in message:
            raise MemberAlreadyInGroupError from exc
        raise
