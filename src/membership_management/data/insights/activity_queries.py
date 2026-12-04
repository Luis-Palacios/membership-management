"""Set-based queries behind leader activity (insights spec, Part 2, rule 34): each takes every group or
leader in scope at once."""

from collections.abc import Collection
from datetime import date

from sqlalchemy import Date, Select, and_, cast, func, select
from sqlalchemy.orm import aliased

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.case_lists import _overdue
from membership_management.data.care.models import (
    CareCase,
    CareCaseOwner,
    CareLogEntry,
    CareLogEntryParticipant,
    CareLogStatus,
    CareStatus,
)
from membership_management.data.care.queries import care_log_visible_condition, care_visible_condition
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import (
    ReportConversation,
    ReportConversationComment,
    SmallGroup,
    SmallGroupMember,
    SmallGroupNoMeetingWeek,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupReportItem,
    SmallGroupRole,
)
from membership_management.data.small_groups.queries import submitted_report_condition


def report_stats_query(report_ids: Collection[int], church_timezone: str) -> Select:
    """Rule 24: for these submitted reports, their date, kind, church-wide link, the church date they were
    submitted and how many attendance rows carry an observation and how many items they hold."""
    observation = SmallGroupReportAttendance.observation
    observations = (
        select(func.count())
        .where(
            SmallGroupReportAttendance.report_id == SmallGroupReport.id,
            observation.is_not(None),
            func.btrim(observation) != "",
        )
        .scalar_subquery()
    )
    items = (
        select(func.count()).where(SmallGroupReportItem.report_id == SmallGroupReport.id).scalar_subquery()
    )
    return select(
        SmallGroupReport.id.label("report_id"),
        SmallGroupReport.meeting_date.label("meeting_date"),
        SmallGroupReport.held.label("held"),
        SmallGroupReport.no_meeting_week_id.label("no_meeting_week_id"),
        cast(func.timezone(church_timezone, SmallGroupReport.submitted_at), Date).label("submitted_on"),
        observations.label("observation_count"),
        items.label("item_count"),
    ).where(SmallGroupReport.id.in_(report_ids), submitted_report_condition())


def no_meeting_week_starts_query(first_sunday: date, last: date) -> Select:
    """The church-wide no meeting weeks (their Sundays) from `first_sunday` (the Sunday of the period's
    first day) through `last`."""
    return select(SmallGroupNoMeetingWeek.week_start).where(
        SmallGroupNoMeetingWeek.week_start >= first_sunday, SmallGroupNoMeetingWeek.week_start <= last
    )


def leaders_query(group_ids: Collection[int] | None, member_id: int | None = None) -> Select:
    """Rule 23: whoever leads or co-leads an open group today, by name; `group_ids` None is every group,
    `member_id` only that member."""
    query = (
        select(
            SmallGroupMember.small_group_id.label("group_id"),
            Member.id.label("member_id"),
            Member.name.label("name"),
            SmallGroupMember.role.label("role"),
        )
        .join(Member, Member.id == SmallGroupMember.member_id)
        .join(SmallGroup, SmallGroup.id == SmallGroupMember.small_group_id)
        .where(
            SmallGroupMember.left_at.is_(None),
            SmallGroupMember.role.in_([SmallGroupRole.LEADER, SmallGroupRole.CO_LEADER]),
            SmallGroup.closed_at.is_(None),
        )
        .order_by(Member.name, Member.id, SmallGroupMember.small_group_id)
    )
    if group_ids is not None:
        query = query.where(SmallGroupMember.small_group_id.in_(group_ids))
    if member_id is not None:
        query = query.where(SmallGroupMember.member_id == member_id)
    return query


def elder_comments_query(
    group_ids: Collection[int] | None, first: date, last: date, church_timezone: str
) -> Select:
    """Rule 25: each elder-side comment (not deleted) written in the period on a thread of these groups'
    reports, with the first leaders-side comment after it in the same thread. `group_ids` None is every
    group."""
    reply = aliased(ReportConversationComment)
    replied_at = (
        select(func.min(reply.created_at))
        .where(
            reply.conversation_id == ReportConversationComment.conversation_id,
            reply.side == "leaders",
            reply.deleted_at.is_(None),
            reply.created_at > ReportConversationComment.created_at,
        )
        .scalar_subquery()
    )
    day = cast(func.timezone(church_timezone, ReportConversationComment.created_at), Date)
    query = (
        select(
            SmallGroupReport.small_group_id.label("group_id"),
            ReportConversationComment.created_at.label("created_at"),
            replied_at.label("replied_at"),
        )
        .join(ReportConversation, ReportConversation.id == ReportConversationComment.conversation_id)
        .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id)
        .where(
            ReportConversationComment.side == "elders",
            ReportConversationComment.deleted_at.is_(None),
            day.between(first, last),
        )
    )
    if group_ids is not None:
        query = query.where(SmallGroupReport.small_group_id.in_(group_ids))
    return query


def care_log_counts_query(
    viewer: CareLogViewer, member_ids: Collection[int], first: date, last: date
) -> Select:
    """Rule 27: per author, the done entries they wrote dated in the period, and the plans of theirs dated
    in the period that are now done (completed), cancelled or still planned (the period ends yesterday, so
    a plan still planned is past due). Only entries the viewer can see."""
    done = CareLogEntry.status == CareLogStatus.DONE
    return (
        select(
            CareLogEntry.author_member_id.label("member_id"),
            func.count().filter(done).label("wrote"),
            func.count().filter(and_(done, CareLogEntry.completed_at.is_not(None))).label("plans_done"),
            func.count().filter(CareLogEntry.status == CareLogStatus.CANCELLED).label("plans_cancelled"),
            func.count().filter(CareLogEntry.status == CareLogStatus.PLANNED).label("plans_past_due"),
        )
        .where(
            CareLogEntry.author_member_id.in_(member_ids),
            CareLogEntry.deleted_at.is_(None),
            CareLogEntry.occurred_on.between(first, last),
            care_log_visible_condition(viewer),
        )
        .group_by(CareLogEntry.author_member_id)
    )


def care_log_took_part_query(
    viewer: CareLogViewer, member_ids: Collection[int], first: date, last: date
) -> Select:
    """Rule 27: per leader, the done entries dated in the period they are named on in "with whom" (care
    rule 3). Read under an alias because the visibility condition has its own subquery over the table."""
    named = aliased(CareLogEntryParticipant)
    return (
        select(named.member_id.label("member_id"), func.count().label("total"))
        .join(CareLogEntry, CareLogEntry.id == named.entry_id)
        .where(
            named.member_id.in_(member_ids),
            CareLogEntry.status == CareLogStatus.DONE,
            CareLogEntry.deleted_at.is_(None),
            CareLogEntry.occurred_on.between(first, last),
            care_log_visible_condition(viewer),
        )
        .group_by(named.member_id)
    )


def conversation_comments_query(
    member_ids: Collection[int],
    first: date,
    last: date,
    church_timezone: str,
    readable_group_ids: Collection[int] | None = None,
) -> Select:
    """Rule 28: per member, the leaders-side comments (not deleted) they wrote in the period.

    `readable_group_ids` is the viewer's observation audience (rule 2): only threads on those groups' reports
    count. None means every group."""
    day = cast(func.timezone(church_timezone, ReportConversationComment.created_at), Date)
    query = select(
        ReportConversationComment.author_member_id.label("member_id"), func.count().label("total")
    ).where(
        ReportConversationComment.author_member_id.in_(member_ids),
        ReportConversationComment.side == "leaders",
        ReportConversationComment.deleted_at.is_(None),
        day.between(first, last),
    )
    if readable_group_ids is not None:
        query = (
            query.join(ReportConversation, ReportConversation.id == ReportConversationComment.conversation_id)
            .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id)
            .where(SmallGroupReport.small_group_id.in_(readable_group_ids))
        )
    return query.group_by(ReportConversationComment.author_member_id)


def cares_owned_query(viewer: CareLogViewer, member_ids: Collection[int], today: date) -> Select:
    """Rule 29: per member, the open or monitoring cares they own today (that the viewer can open) and how
    many have an overdue check-in (care rule 23: its date is before today)."""
    owner = aliased(CareCaseOwner)
    return (
        select(
            owner.member_id.label("member_id"),
            func.count().label("owned"),
            func.count().filter(_overdue(today)).label("overdue"),
        )
        .join(CareCase, CareCase.id == owner.care_case_id)
        .where(
            owner.member_id.in_(member_ids),
            CareCase.status.in_([CareStatus.OPEN, CareStatus.MONITORING]),
            care_visible_condition(viewer),
        )
        .group_by(owner.member_id)
    )
