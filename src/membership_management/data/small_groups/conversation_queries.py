from collections.abc import Collection
from datetime import datetime

from sqlalchemy import ColumnElement, Select, String, and_, exists, func, literal, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased, joinedload

from membership_management.data.guests.models import Guest
from membership_management.data.members.models import Member
from membership_management.data.notifications.models import UserNotification
from membership_management.data.small_groups.models import (
    ReportConversation,
    ReportConversationComment,
    ReportConversationRead,
    ReportSection,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupReportItem,
    SmallGroupWatchOptOut,
)
from membership_management.data.small_groups.queries import (
    leads_in_scope_condition,
    submitted_report_condition,
)
from membership_management.data.small_groups.results import PersonKey
from membership_management.data.tenancy import current_church


def person_on_report_query(report_id: int, person: PersonKey) -> Select:
    """The person's attendance row on the report, if they have one."""
    kind, person_id = person
    column = SmallGroupReportAttendance.member_id if kind == "member" else SmallGroupReportAttendance.guest_id
    return select(SmallGroupReportAttendance.id).where(
        SmallGroupReportAttendance.report_id == report_id, column == person_id
    )


def conversation_query(conversation_id: int) -> Select:
    """One thread with its report (for the scope check) and the resolver."""
    return (
        select(ReportConversation)
        .where(ReportConversation.id == conversation_id)
        .options(joinedload(ReportConversation.report), joinedload(ReportConversation.resolved_by))
    )


def section_has_items_query(report_id: int, section: ReportSection) -> Select:
    """True when the report's section has at least one item (a no meeting never has any)."""
    return select(
        exists().where(SmallGroupReportItem.report_id == report_id, SmallGroupReportItem.section == section)
    )


def report_anchor_conversation_query(report_id: int, anchor: PersonKey | ReportSection) -> Select:
    """The report's thread about a member or a guest (by key) or a section."""
    if isinstance(anchor, ReportSection):
        about = ReportConversation.section == anchor
    elif anchor[0] == "member":
        about = ReportConversation.member_id == anchor[1]
    else:
        about = ReportConversation.guest_id == anchor[1]
    return (
        select(ReportConversation)
        .where(ReportConversation.report_id == report_id, about)
        .options(joinedload(ReportConversation.resolved_by))
    )


def report_conversation_summaries_query(report_id: int, user_id: str) -> Select:
    """The report's threads with the live comment count and the caller's `last_read_at`."""
    return _conversation_summaries_query(user_id).where(ReportConversation.report_id == report_id)


def section_conversation_summaries_query(report_ids: frozenset[int], user_id: str) -> Select:
    """The section threads of several reports, as `report_conversation_summaries_query`."""
    return _conversation_summaries_query(user_id).where(
        ReportConversation.report_id.in_(report_ids), ReportConversation.section.is_not(None)
    )


def _conversation_summaries_query(user_id: str) -> Select:
    comment_count = (
        select(func.count(ReportConversationComment.id))
        .where(
            ReportConversationComment.conversation_id == ReportConversation.id,
            ReportConversationComment.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    read = aliased(ReportConversationRead)
    about_member = aliased(Member)
    about_guest = aliased(Guest)
    return (
        select(
            ReportConversation.id.label("id"),
            ReportConversation.report_id.label("report_id"),
            ReportConversation.member_id.label("member_id"),
            ReportConversation.guest_id.label("guest_id"),
            about_member.name.label("member_name"),
            about_guest.name.label("guest_name"),
            ReportConversation.section.label("section"),
            ReportConversation.status.label("status"),
            comment_count.label("comment_count"),
            ReportConversation.last_comment_at.label("last_comment_at"),
            ReportConversation.last_comment_side.label("last_comment_side"),
            ReportConversation.last_comment_user_id.label("last_comment_user_id"),
            read.last_read_at.label("last_read_at"),
        )
        # Outer: a section thread has neither.
        .outerjoin(about_member, about_member.id == ReportConversation.member_id)
        .outerjoin(about_guest, about_guest.id == ReportConversation.guest_id)
        .outerjoin(read, (read.conversation_id == ReportConversation.id) & (read.user_id == user_id))
        .order_by(ReportConversation.last_comment_at.desc(), ReportConversation.id)
    )


def thread_comments_query(conversation_id: int) -> Select:
    """Comments oldest first, with the author's name."""
    return (
        select(
            ReportConversationComment.id.label("id"),
            ReportConversationComment.author_user_id.label("author_user_id"),
            ReportConversationComment.author_member_id.label("author_member_id"),
            Member.name.label("author_name"),
            ReportConversationComment.side.label("side"),
            ReportConversationComment.body.label("body"),
            ReportConversationComment.created_at.label("created_at"),
            ReportConversationComment.edited_at.label("edited_at"),
            ReportConversationComment.deleted_at.label("deleted_at"),
        )
        .join(Member, Member.id == ReportConversationComment.author_member_id)
        .where(ReportConversationComment.conversation_id == conversation_id)
        .order_by(ReportConversationComment.created_at, ReportConversationComment.id)
    )


def last_read_query(conversation_id: int, user_id: str) -> Select:
    return select(ReportConversationRead.last_read_at).where(
        ReportConversationRead.conversation_id == conversation_id,
        ReportConversationRead.user_id == user_id,
    )


def lock_conversation_query(conversation_id: int) -> Select:
    return select(ReportConversation.id).where(ReportConversation.id == conversation_id).with_for_update()


def comment_query(comment_id: int) -> Select:
    """One comment with its thread and the thread's report (for the scope check)."""
    return (
        select(ReportConversationComment)
        .where(ReportConversationComment.id == comment_id)
        .options(
            joinedload(ReportConversationComment.conversation).joinedload(ReportConversation.report),
            joinedload(ReportConversationComment.conversation).joinedload(ReportConversation.resolved_by),
        )
    )


def newest_live_comment_query(conversation_id: int) -> Select:
    return (
        select(
            ReportConversationComment.id.label("id"),
            ReportConversationComment.created_at.label("created_at"),
            ReportConversationComment.side.label("side"),
            ReportConversationComment.author_user_id.label("author_user_id"),
        )
        .where(
            ReportConversationComment.conversation_id == conversation_id,
            ReportConversationComment.deleted_at.is_(None),
        )
        .order_by(ReportConversationComment.created_at.desc(), ReportConversationComment.id.desc())
        .limit(1)
    )


def _audience_filters(group_ids: frozenset[int] | None) -> list[ColumnElement[bool]]:
    """A draft has no conversations (report auto-save rule 16); the filter keeps one from ever leaking."""
    submitted = submitted_report_condition()
    return [submitted] if group_ids is None else [submitted, SmallGroupReport.small_group_id.in_(group_ids)]


def _needs_reply(my_side: str) -> ColumnElement[bool]:
    return and_(ReportConversation.status == "open", ReportConversation.last_comment_side != my_side)


def _caller_read() -> type[ReportConversationRead]:
    """The caller's read rows, aliased; outer-join with `_join_caller_read`."""
    return aliased(ReportConversationRead, name="caller_read")


def _join_caller_read(query: Select, read: type[ReportConversationRead], user_id: str) -> Select:
    return query.outerjoin(read, and_(read.conversation_id == ReportConversation.id, read.user_id == user_id))


def _unread(read: type[ReportConversationRead], user_id: str) -> ColumnElement[bool]:
    """Rule 11 in SQL (the twin of `is_unread`, which stays for the row flags): the newest comment is
    someone else's and newer than the caller's `last_read_at`. Needs `read` outer-joined."""
    return and_(
        ReportConversation.last_comment_user_id != user_id,
        or_(read.last_read_at.is_(None), read.last_read_at < ReportConversation.last_comment_at),
    )


def inbox_counts_query(group_ids: frozenset[int] | None, user_id: str, my_side: str) -> Select:
    """The four tab counts in one pass. `open` includes `reply`; `unread` is any status."""
    read = _caller_read()
    query = (
        select(
            func.count().filter(_needs_reply(my_side)).label("reply"),
            func.count().filter(ReportConversation.status == "open").label("open"),
            func.count().filter(ReportConversation.status == "resolved").label("resolved"),
            func.count().filter(_unread(read, user_id)).label("unread"),
        )
        .select_from(ReportConversation)
        .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id)
    )
    return _join_caller_read(query, read, user_id).where(*_audience_filters(group_ids))


def _tab_filter(
    tab: str, my_side: str, read: type[ReportConversationRead], user_id: str
) -> ColumnElement[bool]:
    if tab == "reply":
        return _needs_reply(my_side)
    if tab == "unread":
        return _unread(read, user_id)
    return ReportConversation.status == ("resolved" if tab == "resolved" else "open")


def _tab_threads(
    group_ids: frozenset[int] | None,
    user_id: str,
    my_side: str,
    tab: str,
    small_group_id: int | None,
    resolved_since: datetime | None = None,
) -> Select:
    """`FROM` threads of the tab in the caller's audience (and group, and resolved period: rule 15,
    Part 1d, only meaningful on `resolved`); the caller picks the columns."""
    read = _caller_read()
    query = _join_caller_read(
        select()
        .select_from(ReportConversation)
        .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id),
        read,
        user_id,
    ).where(_tab_filter(tab, my_side, read, user_id), *_audience_filters(group_ids))
    if small_group_id is not None:
        query = query.where(SmallGroupReport.small_group_id == small_group_id)
    if resolved_since is not None:
        query = query.where(ReportConversation.resolved_at >= resolved_since)
    return query


def badge_query(group_ids: frozenset[int] | None, user_id: str, my_side: str) -> Select:
    """The sidebar badge in one round trip: the `reply` count (nothing else aggregated) and whether any
    thread is unread (rule 17, the dot): an `EXISTS` over the *Unread* tab's own `FROM`/`WHERE`, no
    group filter, so it is true exactly when the inbox's `counts.unread` is above 0."""
    needs_reply = (
        select(func.count())
        .select_from(ReportConversation)
        .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id)
        .where(_needs_reply(my_side), *_audience_filters(group_ids))
    )
    has_unread = _tab_threads(group_ids, user_id, my_side, "unread", None).add_columns(literal(1)).exists()
    return select(needs_reply.scalar_subquery().label("needs_my_reply"), has_unread.label("has_unread"))


CONVERSATION_SUBJECT_PREFIX = "report_conversation:"


def conversation_subject_key(conversation_id: int) -> str:
    """The `user_notifications.subject_key` of a thread's entries (notifications spec, rule 13)."""
    return f"{CONVERSATION_SUBJECT_PREFIX}{conversation_id}"


def mark_all_read_query(
    group_ids: frozenset[int] | None,
    user_id: str,
    small_group_id: int | None,
    *,
    mark_entries: bool = False,
) -> Select:
    """Rule 17, *Mark all read*, as one statement: every thread in the caller's audience (and group),
    any status, read up to its `last_activity_at` (never `now()`, never backwards). Selects how many
    of them were unread before (the CTEs see the same snapshot, so the count and the write agree).
    With `mark_entries` (the in-app list is on), the caller's unread in-app entries about those same
    threads are marked read in the same statement (notifications spec, rule 13).

    Every thread is marked, not only the unread ones: a thread whose newest comment was deleted isn't
    unread but its mark still has to pass that comment (Part 2's throttle reads it).
    """
    read = _caller_read()
    target = _join_caller_read(
        select(
            ReportConversation.id.label("conversation_id"),
            ReportConversation.last_activity_at.label("activity_at"),
            _unread(read, user_id).label("was_unread"),
        )
        .select_from(ReportConversation)
        .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id),
        read,
        user_id,
    ).where(*_audience_filters(group_ids))
    if small_group_id is not None:
        target = target.where(SmallGroupReport.small_group_id == small_group_id)
    target_cte = target.cte("target")
    upsert = insert(ReportConversationRead).from_select(
        ["church_id", "user_id", "conversation_id", "last_read_at"],
        select(
            literal(current_church().id, String),
            literal(user_id, String),
            target_cte.c.conversation_id,
            target_cte.c.activity_at,
        ),
    )
    upsert = upsert.on_conflict_do_update(
        index_elements=[ReportConversationRead.user_id, ReportConversationRead.conversation_id],
        set_={
            "last_read_at": func.greatest(ReportConversationRead.last_read_at, upsert.excluded.last_read_at)
        },
        # Skip rows already at or past it: no needless row versions.
        where=ReportConversationRead.last_read_at < upsert.excluded.last_read_at,
    )
    # A data-modifying CTE always runs to completion, whether or not the outer query reads it.
    marked = upsert.returning(ReportConversationRead.conversation_id).cte("marked")
    statement = select(func.count()).select_from(target_cte).where(target_cte.c.was_unread).add_cte(marked)
    if mark_entries:
        entry = UserNotification
        entries_read = (
            update(entry)
            .where(
                entry.user_id == user_id,
                entry.read_at.is_(None),
                entry.subject_key.in_(
                    select(func.concat(CONVERSATION_SUBJECT_PREFIX, target_cte.c.conversation_id))
                ),
            )
            .values(read_at=func.now())
            .returning(entry.id)
            .cte("entries_read")
        )
        statement = statement.add_cte(entries_read)
    return statement


def inbox_total_query(
    group_ids: frozenset[int] | None,
    user_id: str,
    my_side: str,
    tab: str,
    small_group_id: int | None,
    resolved_since: datetime | None = None,
) -> Select:
    return _tab_threads(group_ids, user_id, my_side, tab, small_group_id, resolved_since).add_columns(
        func.count()
    )


def inbox_keys_query(
    group_ids: frozenset[int] | None,
    user_id: str,
    my_side: str,
    tab: str,
    small_group_id: int | None,
    resolved_since: datetime | None = None,
) -> Select:
    """The tab's report threads as `(kind, id, last_comment_at)`: merged with the care threads' keys
    (`care/conversation_inbox.py`), cut to a page, then `inbox_rows_query` reads the page's rows."""
    return _tab_threads(group_ids, user_id, my_side, tab, small_group_id, resolved_since).add_columns(
        literal("report", String).label("kind"),
        ReportConversation.id.label("id"),
        ReportConversation.last_comment_at.label("last_comment_at"),
    )


def inbox_rows_query(user_id: str, thread_ids: list[int]) -> Select:
    """The given report threads (one page of the inbox), each with its newest comment (lateral join).

    The comment shown is the newest non-deleted one; a thread whose comments are all deleted shows its
    newest (deleted) one instead, so every row has a `lastComment`. The page is cut first (by the
    caller), so the per-thread comment lookups run for the rows returned, not for every thread.
    """
    last_comment = (
        select(
            ReportConversationComment.author_user_id.label("author_user_id"),
            ReportConversationComment.body.label("body"),
            ReportConversationComment.created_at.label("created_at"),
            ReportConversationComment.deleted_at.label("deleted_at"),
            Member.name.label("author_name"),
        )
        .join(Member, Member.id == ReportConversationComment.author_member_id)
        .where(ReportConversationComment.conversation_id == ReportConversation.id)
        .order_by(
            ReportConversationComment.deleted_at.is_not(None),
            ReportConversationComment.created_at.desc(),
            ReportConversationComment.id.desc(),
        )
        .limit(1)
        .lateral("last_comment")
    )
    comment_count = (
        select(func.count(ReportConversationComment.id))
        .where(
            ReportConversationComment.conversation_id == ReportConversation.id,
            ReportConversationComment.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    about = aliased(Member)
    about_guest = aliased(Guest)
    resolver = aliased(Member)
    read = aliased(ReportConversationRead)
    query = (
        select(
            ReportConversation.id.label("id"),
            ReportConversation.status.label("status"),
            ReportConversation.last_comment_at.label("last_comment_at"),
            ReportConversation.last_comment_side.label("last_comment_side"),
            ReportConversation.last_comment_user_id.label("last_comment_user_id"),
            read.last_read_at.label("last_read_at"),
            about.id.label("member_id"),
            about.name.label("member_name"),
            about_guest.id.label("guest_id"),
            about_guest.name.label("guest_name"),
            ReportConversation.section.label("section"),
            resolver.id.label("resolver_id"),
            resolver.name.label("resolver_name"),
            SmallGroup.id.label("group_id"),
            SmallGroup.name.label("group_name"),
            SmallGroup.closed_at.label("group_closed_at"),
            SmallGroup.audience.label("group_audience"),
            SmallGroupReport.id.label("report_id"),
            SmallGroupReport.meeting_date.label("meeting_date"),
            last_comment.c.author_user_id.label("lc_author_user_id"),
            last_comment.c.author_name.label("lc_author_name"),
            last_comment.c.body.label("lc_body"),
            last_comment.c.created_at.label("lc_created_at"),
            last_comment.c.deleted_at.label("lc_deleted_at"),
            comment_count.label("comment_count"),
        )
        .select_from(ReportConversation)
        .join(SmallGroupReport, SmallGroupReport.id == ReportConversation.report_id)
        .join(SmallGroup, SmallGroup.id == SmallGroupReport.small_group_id)
        # Outer: a section thread has neither a member nor a guest.
        .outerjoin(about, about.id == ReportConversation.member_id)
        .outerjoin(about_guest, about_guest.id == ReportConversation.guest_id)
        .outerjoin(resolver, resolver.id == ReportConversation.resolved_by_member_id)
        .outerjoin(read, and_(read.conversation_id == ReportConversation.id, read.user_id == user_id))
        .join(last_comment, true())
        .where(ReportConversation.id.in_(thread_ids))
    )
    return query


def group_leader_user_ids_query(small_group_id: int) -> Select:
    """Linked users of the group's leaders and co-leaders: the active ones, or for a closed group the
    ones leading when it closed (the same periods as the access scope, `leads_in_scope_condition`)."""
    return (
        select(Member.user_id)
        .join(SmallGroupMember, SmallGroupMember.member_id == Member.id)
        .join(SmallGroup, SmallGroup.id == SmallGroupMember.small_group_id)
        .where(
            SmallGroup.id == small_group_id,
            leads_in_scope_condition(),
            Member.user_id.is_not(None),
        )
        .distinct()
    )


def participant_user_ids_query(conversation_id: int) -> Select:
    """Everyone with a live (not deleted) comment in the thread."""
    return (
        select(ReportConversationComment.author_user_id)
        .where(
            ReportConversationComment.conversation_id == conversation_id,
            ReportConversationComment.deleted_at.is_(None),
        )
        .distinct()
    )


def first_comment_side_query(conversation_id: int) -> Select:
    """The side of the comment that started the thread, deleted or not (the "new" email's title)."""
    return (
        select(ReportConversationComment.side)
        .where(ReportConversationComment.conversation_id == conversation_id)
        .order_by(ReportConversationComment.created_at, ReportConversationComment.id)
        .limit(1)
    )


def watch_opt_out_user_ids_query(small_group_id: int, user_ids: Collection[str]) -> Select:
    """Those among `user_ids` who stopped watching the group (rule 21)."""
    return select(SmallGroupWatchOptOut.user_id).where(
        SmallGroupWatchOptOut.small_group_id == small_group_id,
        SmallGroupWatchOptOut.user_id.in_(user_ids),
    )
