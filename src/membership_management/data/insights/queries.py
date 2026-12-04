"""Set-based queries behind the insights (rule 34): each takes every group in scope at once."""

from collections.abc import Collection
from datetime import date

from sqlalchemy import (
    ColumnElement,
    Date,
    Select,
    and_,
    cast,
    false,
    func,
    literal,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.orm import InstrumentedAttribute, aliased

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.models import (
    CareCase,
    CareCasePerson,
    CareLogEntry,
    CareLogEntryPerson,
    CareLogStatus,
)
from membership_management.data.care.queries import care_log_visible_condition, care_visible_condition
from membership_management.data.guests.models import Guest, GuestStatus
from membership_management.data.members.models import Member, MemberStatus
from membership_management.data.small_groups.access_rules import SmallGroupScope
from membership_management.data.small_groups.models import (
    ReportConversation,
    ReportConversationComment,
    ReportSection,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupReportItem,
    SmallGroupReportItemPerson,
    SmallGroupRole,
)
from membership_management.data.small_groups.queries import latest_held_reports, submitted_report_condition


def people_of_groups_query(group_ids: Collection[int] | None, own_member_id: int | None) -> Select:
    """Rule 3: members and guests with an active period today as a **plain participant** (leaders and
    co-leaders are never listed for their group) in an open group, whose own status is active, except the
    viewer's own member. `group_ids` None is every open group."""
    query = (
        select(
            SmallGroup.id.label("group_id"),
            SmallGroup.name.label("group_name"),
            SmallGroupMember.member_id.label("member_id"),
            SmallGroupMember.guest_id.label("guest_id"),
            func.coalesce(Member.name, Guest.name).label("name"),
            SmallGroupMember.joined_at.label("joined_at"),
        )
        .join(SmallGroup, SmallGroup.id == SmallGroupMember.small_group_id)
        .outerjoin(Member, Member.id == SmallGroupMember.member_id)
        .outerjoin(Guest, Guest.id == SmallGroupMember.guest_id)
        .where(
            SmallGroupMember.left_at.is_(None),
            SmallGroup.closed_at.is_(None),
            SmallGroupMember.role == SmallGroupRole.MEMBER,
            or_(Member.status == MemberStatus.ACTIVE, Guest.status == GuestStatus.ACTIVE),
        )
        .order_by(SmallGroup.name, SmallGroup.id, func.coalesce(Member.name, Guest.name))
    )
    if group_ids is not None:
        query = query.where(SmallGroup.id.in_(group_ids))
    if own_member_id is not None:
        query = query.where(
            or_(SmallGroupMember.member_id.is_(None), SmallGroupMember.member_id != own_member_id)
        )
    return query


def attendance_window_query(group_ids: Collection[int], before: date, report_limit: int) -> Select:
    """Every group's latest `report_limit` held, submitted reports strictly before `before`, with each
    person's attendance row. The window itself is `latest_held_reports`, the one `missed_streaks_by_person`
    reads (reports rule 11). `rank` 1 is a group's newest report."""
    ranked = latest_held_reports(group_ids, before, report_limit)
    observation = SmallGroupReportAttendance.observation
    return (
        select(
            ranked.c.group_id,
            ranked.c.report_id,
            ranked.c.meeting_date,
            ranked.c.rank,
            SmallGroupReportAttendance.member_id.label("member_id"),
            SmallGroupReportAttendance.guest_id.label("guest_id"),
            SmallGroupReportAttendance.attended_group.label("attended_group"),
            SmallGroupReportAttendance.attended_church.label("attended_church"),
            and_(observation.is_not(None), func.btrim(observation) != "").label("has_observation"),
        )
        .join(SmallGroupReportAttendance, SmallGroupReportAttendance.report_id == ranked.c.report_id)
        .order_by(ranked.c.group_id, ranked.c.rank)
    )


def closed_periods_query(
    group_ids: Collection[int], member_ids: Collection[int], guest_ids: Collection[int]
) -> Select:
    """The ended periods (any role) of these people in these groups, for chaining a role change into one
    unbroken stay (`rules.unbroken_start`)."""
    return select(
        SmallGroupMember.small_group_id.label("group_id"),
        SmallGroupMember.member_id.label("member_id"),
        SmallGroupMember.guest_id.label("guest_id"),
        SmallGroupMember.joined_at.label("joined_at"),
        SmallGroupMember.left_at.label("left_at"),
    ).where(
        SmallGroupMember.left_at.is_not(None),
        SmallGroupMember.small_group_id.in_(group_ids),
        _about(SmallGroupMember.member_id, SmallGroupMember.guest_id, member_ids, guest_ids),
    )


def _about(
    member_col: InstrumentedAttribute[int | None],
    guest_col: InstrumentedAttribute[int | None],
    member_ids: Collection[int],
    guest_ids: Collection[int],
) -> ColumnElement[bool]:
    return or_(
        member_col.in_(member_ids) if member_ids else false(),
        guest_col.in_(guest_ids) if guest_ids else false(),
    )


def last_attended_query(
    group_ids: Collection[int], member_ids: Collection[int], guest_ids: Collection[int]
) -> Select:
    """The newest meeting each person attended in each of these groups (any time; the service compares it
    with the join date)."""
    return (
        select(
            SmallGroupReport.small_group_id.label("group_id"),
            SmallGroupReportAttendance.member_id.label("member_id"),
            SmallGroupReportAttendance.guest_id.label("guest_id"),
            func.max(SmallGroupReport.meeting_date).label("last_attended"),
        )
        .join(SmallGroupReport, SmallGroupReport.id == SmallGroupReportAttendance.report_id)
        .where(
            SmallGroupReport.small_group_id.in_(group_ids),
            SmallGroupReport.held.is_(True),
            submitted_report_condition(),
            SmallGroupReportAttendance.attended_group.is_(True),
            _about(
                SmallGroupReportAttendance.member_id,
                SmallGroupReportAttendance.guest_id,
                member_ids,
                guest_ids,
            ),
        )
        .group_by(
            SmallGroupReport.small_group_id,
            SmallGroupReportAttendance.member_id,
            SmallGroupReportAttendance.guest_id,
        )
    )


def _in_groups(
    group_col: InstrumentedAttribute[int], group_ids: Collection[int] | None
) -> ColumnElement[bool]:
    """`group_ids` None is every group."""
    return group_col.in_(group_ids) if group_ids is not None else true()


def touches_query(
    *,
    viewer: CareLogViewer,
    scope: SmallGroupScope,
    observation_groups: frozenset[int] | None,
    member_ids: Collection[int],
    guest_ids: Collection[int],
    church_timezone: str,
    between: tuple[date, date] | None = None,
) -> Select | None:
    """Rules 1 and 2: the newest date of each kind of pastoral touch about these people that the viewer can
    see, one row per person and kind. None when nothing can be a touch (no one asked about). `between`
    (first and last day, both included) keeps only touches dated inside it (Part 2, *People reached*)."""
    if not member_ids and not guest_ids:
        return None

    def within(day: ColumnElement[date] | InstrumentedAttribute[date]) -> ColumnElement[bool]:
        return day.between(*between) if between is not None else true()

    report_scope = None if scope.full else scope.group_ids
    parts: list[Select] = []

    # An observation on their attendance row of a held, submitted report (reports rule 9).
    if observation_groups is None or observation_groups:
        observation = SmallGroupReportAttendance.observation
        parts.append(
            select(
                SmallGroupReportAttendance.member_id.label("member_id"),
                SmallGroupReportAttendance.guest_id.label("guest_id"),
                SmallGroupReport.meeting_date.label("touched_on"),
                literal("observation").label("kind"),
            )
            .join(SmallGroupReport, SmallGroupReport.id == SmallGroupReportAttendance.report_id)
            .where(
                SmallGroupReport.held.is_(True),
                submitted_report_condition(),
                observation.is_not(None),
                func.btrim(observation) != "",
                within(SmallGroupReport.meeting_date),
                _in_groups(SmallGroupReport.small_group_id, observation_groups),
                _about(
                    SmallGroupReportAttendance.member_id,
                    SmallGroupReportAttendance.guest_id,
                    member_ids,
                    guest_ids,
                ),
            )
        )

    # A done care log entry about them, as the care log shows it (care rules 3 and 8). The visibility
    # condition has its own subqueries over the entry's people, so this one reads them under an alias
    # (otherwise SQLAlchemy would correlate those subqueries away).
    about = aliased(CareLogEntryPerson)
    parts.append(
        select(
            about.member_id.label("member_id"),
            about.guest_id.label("guest_id"),
            CareLogEntry.occurred_on.label("touched_on"),
            literal("careLog").label("kind"),
        )
        .join(CareLogEntry, CareLogEntry.id == about.entry_id)
        .where(
            CareLogEntry.status == CareLogStatus.DONE,
            CareLogEntry.deleted_at.is_(None),
            within(CareLogEntry.occurred_on),
            care_log_visible_condition(viewer),
            _about(about.member_id, about.guest_id, member_ids, guest_ids),
        )
    )

    # A tag of them in an item of a held, submitted report in the reports scope; as in the person timeline,
    # a follow-up item only counts inside the observation audience (prayer and praise anywhere in scope).
    if report_scope is None or report_scope:
        follow_up_visible = (
            true()
            if observation_groups is None
            else or_(
                SmallGroupReportItem.section != ReportSection.FOLLOW_UP,
                SmallGroupReport.small_group_id.in_(observation_groups),
            )
        )
        parts.append(
            select(
                SmallGroupReportItemPerson.member_id.label("member_id"),
                SmallGroupReportItemPerson.guest_id.label("guest_id"),
                SmallGroupReport.meeting_date.label("touched_on"),
                literal("tag").label("kind"),
            )
            .join(SmallGroupReportItem, SmallGroupReportItem.id == SmallGroupReportItemPerson.item_id)
            .join(SmallGroupReport, SmallGroupReport.id == SmallGroupReportItem.report_id)
            .where(
                SmallGroupReport.held.is_(True),
                submitted_report_condition(),
                within(SmallGroupReport.meeting_date),
                _in_groups(SmallGroupReport.small_group_id, report_scope),
                follow_up_visible,
                _about(
                    SmallGroupReportItemPerson.member_id,
                    SmallGroupReportItemPerson.guest_id,
                    member_ids,
                    guest_ids,
                ),
            )
        )

    # A comment in a thread about them (conversations rule 23); the date is the church date.
    if observation_groups is None or observation_groups:
        comment_day = cast(func.timezone(church_timezone, ReportConversationComment.created_at), Date)
        parts.append(
            select(
                ReportConversation.member_id.label("member_id"),
                ReportConversation.guest_id.label("guest_id"),
                comment_day.label("touched_on"),
                literal("conversation").label("kind"),
            )
            .join(ReportConversation, ReportConversation.id == ReportConversationComment.conversation_id)
            .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id)
            .where(
                ReportConversationComment.deleted_at.is_(None),
                within(comment_day),
                _in_groups(SmallGroupReport.small_group_id, observation_groups),
                _about(ReportConversation.member_id, ReportConversation.guest_id, member_ids, guest_ids),
            )
        )

    # Activity on a care they are one of the people of (care rule 18).
    care_person = aliased(CareCasePerson)
    care_day = cast(func.timezone(church_timezone, CareCase.last_activity_at), Date)
    parts.append(
        select(
            care_person.member_id.label("member_id"),
            care_person.guest_id.label("guest_id"),
            care_day.label("touched_on"),
            literal("care").label("kind"),
        )
        .join(CareCase, CareCase.id == care_person.care_case_id)
        .where(
            within(care_day),
            care_visible_condition(viewer),
            _about(care_person.member_id, care_person.guest_id, member_ids, guest_ids),
        )
    )

    touches = union_all(*parts).subquery("touches")
    return select(
        touches.c.member_id,
        touches.c.guest_id,
        touches.c.kind,
        func.max(touches.c.touched_on).label("touched_on"),
    ).group_by(touches.c.member_id, touches.c.guest_id, touches.c.kind)


def care_evidence_query(
    viewer: CareLogViewer, member_ids: Collection[int], guest_ids: Collection[int], since: date
) -> Select | None:
    """Done, visible care log entries about these people dated `since` or later, for *Checked on*."""
    if not member_ids and not guest_ids:
        return None
    # Aliases, for the reason in `touches_query`: the visibility condition has its own subqueries over
    # the entry's people and members.
    about = aliased(CareLogEntryPerson)
    author = aliased(Member)
    return (
        select(
            about.member_id.label("member_id"),
            about.guest_id.label("guest_id"),
            CareLogEntry.id.label("entry_id"),
            CareLogEntry.occurred_on.label("occurred_on"),
            CareLogEntry.kind.label("kind"),
            author.name.label("author_name"),
        )
        .join(CareLogEntry, CareLogEntry.id == about.entry_id)
        .join(author, author.id == CareLogEntry.author_member_id)
        .where(
            CareLogEntry.status == CareLogStatus.DONE,
            CareLogEntry.deleted_at.is_(None),
            CareLogEntry.occurred_on >= since,
            care_log_visible_condition(viewer),
            _about(about.member_id, about.guest_id, member_ids, guest_ids),
        )
    )
