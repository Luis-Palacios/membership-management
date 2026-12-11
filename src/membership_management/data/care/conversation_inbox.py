"""The care threads in the Conversations inbox (care-sharing spec, Part 2, rule 23): the twins of the
report threads' tab queries in `small_groups/conversation_queries.py`, over the care tables.

The audience is the entry's: `care_log_visible_condition(viewer)` over a done entry that isn't deleted
(the caller passes a viewer only when they hold `careLog: view`). The group filter keeps threads whose
entry is about someone currently in the group (care rule 52). `small_groups/conversation_services.py`
puts these next to the report threads, in every tab, count, the badge and *Mark all read*.
"""

from datetime import datetime

from sqlalchemy import ColumnElement, Select, String, and_, func, literal, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.conversation_queries import CONVERSATION_SUBJECT_PREFIX
from membership_management.data.care.models import (
    CareLogConversation,
    CareLogConversationComment,
    CareLogConversationRead,
    CareLogEntry,
    CareLogEntryPerson,
    CareLogStatus,
)
from membership_management.data.care.queries import about_person_in_group, care_log_visible_condition
from membership_management.data.guests.models import Guest
from membership_management.data.members.models import Member
from membership_management.data.notifications.models import UserNotification
from membership_management.data.tenancy import current_church


def _audience(viewer: CareLogViewer, small_group_id: int | None = None) -> list[ColumnElement[bool]]:
    """Done, not deleted, seen by the caller (and about someone in the group, when filtering)."""
    conditions = [
        CareLogEntry.deleted_at.is_(None),
        CareLogEntry.status == CareLogStatus.DONE,
        care_log_visible_condition(viewer),
    ]
    if small_group_id is not None:
        conditions.append(about_person_in_group(small_group_id))
    return conditions


def _needs_reply(my_side: str) -> ColumnElement[bool]:
    return and_(CareLogConversation.status == "open", CareLogConversation.last_comment_side != my_side)


def _caller_read() -> type[CareLogConversationRead]:
    return aliased(CareLogConversationRead, name="caller_read")


def _unread(read: type[CareLogConversationRead], user_id: str) -> ColumnElement[bool]:
    """Conversations rule 11 in SQL: the newest comment is someone else's and newer than the caller's read."""
    return and_(
        CareLogConversation.last_comment_user_id != user_id,
        or_(read.last_read_at.is_(None), read.last_read_at < CareLogConversation.last_comment_at),
    )


def _threads(
    viewer: CareLogViewer, user_id: str, small_group_id: int | None = None
) -> tuple[Select, type[CareLogConversationRead]]:
    """`FROM` the caller's threads with their read row outer-joined; the caller picks the columns."""
    read = _caller_read()
    query = (
        select()
        .select_from(CareLogConversation)
        .join(CareLogEntry, CareLogEntry.id == CareLogConversation.care_log_entry_id)
        .outerjoin(read, and_(read.conversation_id == CareLogConversation.id, read.user_id == user_id))
        .where(*_audience(viewer, small_group_id))
    )
    return query, read


def counts_query(viewer: CareLogViewer, user_id: str, my_side: str) -> Select:
    """The four tab counts of the care threads, in one pass (`open` includes `reply`)."""
    query, read = _threads(viewer, user_id)
    return query.add_columns(
        func.count().filter(_needs_reply(my_side)).label("reply"),
        func.count().filter(CareLogConversation.status == "open").label("open"),
        func.count().filter(CareLogConversation.status == "resolved").label("resolved"),
        func.count().filter(_unread(read, user_id)).label("unread"),
    )


def _tab_filter(
    tab: str, my_side: str, read: type[CareLogConversationRead], user_id: str
) -> ColumnElement[bool]:
    if tab == "reply":
        return _needs_reply(my_side)
    if tab == "unread":
        return _unread(read, user_id)
    return CareLogConversation.status == ("resolved" if tab == "resolved" else "open")


def _tab_threads(
    viewer: CareLogViewer,
    user_id: str,
    my_side: str,
    tab: str,
    small_group_id: int | None,
    resolved_since: datetime | None,
) -> Select:
    query, read = _threads(viewer, user_id, small_group_id)
    query = query.where(_tab_filter(tab, my_side, read, user_id))
    if resolved_since is not None:
        query = query.where(CareLogConversation.resolved_at >= resolved_since)
    return query


def total_query(
    viewer: CareLogViewer,
    user_id: str,
    my_side: str,
    tab: str,
    small_group_id: int | None,
    resolved_since: datetime | None,
) -> Select:
    return _tab_threads(viewer, user_id, my_side, tab, small_group_id, resolved_since).add_columns(
        func.count()
    )


def keys_query(
    viewer: CareLogViewer,
    user_id: str,
    my_side: str,
    tab: str,
    small_group_id: int | None,
    resolved_since: datetime | None,
) -> Select:
    """The tab's threads as `(kind, id, last_comment_at)`, to be merged with the report threads' keys."""
    return _tab_threads(viewer, user_id, my_side, tab, small_group_id, resolved_since).add_columns(
        literal("care", String).label("kind"),
        CareLogConversation.id.label("id"),
        CareLogConversation.last_comment_at.label("last_comment_at"),
    )


def needs_reply_count_query(viewer: CareLogViewer, user_id: str, my_side: str) -> Select:
    """The badge's number for the care threads."""
    query, _ = _threads(viewer, user_id)
    return query.where(_needs_reply(my_side)).add_columns(func.count())


def has_unread_query(viewer: CareLogViewer, user_id: str, my_side: str) -> Select:
    """The badge's dot for the care threads: an `EXISTS` over the *Unread* tab's own `FROM`/`WHERE`."""
    return select(
        _tab_threads(viewer, user_id, my_side, "unread", None, None).add_columns(literal(1)).exists()
    )


def mark_all_read_query(
    viewer: CareLogViewer, user_id: str, small_group_id: int | None, *, mark_entries: bool = False
) -> Select:
    """*Mark all read* for the care threads, as `conversation_queries.mark_all_read_query`: every thread in
    the caller's audience (and group), any status, read up to its `last_activity_at`, never backwards."""
    query, read = _threads(viewer, user_id, small_group_id)
    target_cte = query.add_columns(
        CareLogConversation.id.label("conversation_id"),
        CareLogConversation.last_activity_at.label("activity_at"),
        _unread(read, user_id).label("was_unread"),
    ).cte("target")
    upsert = insert(CareLogConversationRead).from_select(
        ["church_id", "user_id", "conversation_id", "last_read_at"],
        select(
            literal(current_church().id, String),
            literal(user_id, String),
            target_cte.c.conversation_id,
            target_cte.c.activity_at,
        ),
    )
    upsert = upsert.on_conflict_do_update(
        index_elements=[CareLogConversationRead.user_id, CareLogConversationRead.conversation_id],
        set_={
            "last_read_at": func.greatest(CareLogConversationRead.last_read_at, upsert.excluded.last_read_at)
        },
        where=CareLogConversationRead.last_read_at < upsert.excluded.last_read_at,
    )
    marked = upsert.returning(CareLogConversationRead.conversation_id).cte("marked")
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


def rows_query(thread_ids: list[int], user_id: str) -> Select:
    """The threads of one page, each with its newest comment (lateral join), its entry and the resolver."""
    last_comment = (
        select(
            CareLogConversationComment.author_user_id.label("author_user_id"),
            CareLogConversationComment.body.label("body"),
            CareLogConversationComment.created_at.label("created_at"),
            CareLogConversationComment.deleted_at.label("deleted_at"),
            Member.name.label("author_name"),
        )
        .join(Member, Member.id == CareLogConversationComment.author_member_id)
        .where(CareLogConversationComment.conversation_id == CareLogConversation.id)
        .order_by(
            CareLogConversationComment.deleted_at.is_not(None),
            CareLogConversationComment.created_at.desc(),
            CareLogConversationComment.id.desc(),
        )
        .limit(1)
        .lateral("last_comment")
    )
    comment_count = (
        select(func.count(CareLogConversationComment.id))
        .where(
            CareLogConversationComment.conversation_id == CareLogConversation.id,
            CareLogConversationComment.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    resolver = aliased(Member)
    read = aliased(CareLogConversationRead)
    return (
        select(
            CareLogConversation.id.label("id"),
            CareLogConversation.status.label("status"),
            CareLogConversation.last_comment_at.label("last_comment_at"),
            CareLogConversation.last_comment_side.label("last_comment_side"),
            CareLogConversation.last_comment_user_id.label("last_comment_user_id"),
            read.last_read_at.label("last_read_at"),
            resolver.id.label("resolver_id"),
            resolver.name.label("resolver_name"),
            CareLogEntry.id.label("entry_id"),
            CareLogEntry.kind.label("entry_kind"),
            CareLogEntry.occurred_on.label("entry_occurred_on"),
            last_comment.c.author_user_id.label("lc_author_user_id"),
            last_comment.c.author_name.label("lc_author_name"),
            last_comment.c.body.label("lc_body"),
            last_comment.c.created_at.label("lc_created_at"),
            last_comment.c.deleted_at.label("lc_deleted_at"),
            comment_count.label("comment_count"),
        )
        .select_from(CareLogConversation)
        .join(CareLogEntry, CareLogEntry.id == CareLogConversation.care_log_entry_id)
        .outerjoin(resolver, resolver.id == CareLogConversation.resolved_by_member_id)
        .outerjoin(read, and_(read.conversation_id == CareLogConversation.id, read.user_id == user_id))
        .join(last_comment, true())
        .where(CareLogConversation.id.in_(thread_ids))
    )


def entry_people_query(entry_ids: list[int]) -> Select:
    """The people the entries are about, with their names, in the order they were written."""
    about = aliased(Member)
    about_guest = aliased(Guest)
    return (
        select(
            CareLogEntryPerson.entry_id.label("entry_id"),
            about.id.label("member_id"),
            about.name.label("member_name"),
            about_guest.id.label("guest_id"),
            about_guest.name.label("guest_name"),
        )
        .outerjoin(about, about.id == CareLogEntryPerson.member_id)
        .outerjoin(about_guest, about_guest.id == CareLogEntryPerson.guest_id)
        .where(CareLogEntryPerson.entry_id.in_(entry_ids))
        .order_by(CareLogEntryPerson.id)
    )
