"""Queries of care log conversations (care-sharing spec, Part 2): the thread of one entry, its comments,
the row indicators of the entry schema. The twins of `small_groups/conversation_queries.py` over the
care tables; the inbox's own queries are in this module too (see the section at the end)."""

from collections.abc import Collection

from sqlalchemy import Select, func, select
from sqlalchemy.orm import aliased, joinedload

from membership_management.data.care.models import (
    CareLogConversation,
    CareLogConversationComment,
    CareLogConversationRead,
)
from membership_management.data.members.models import Member

CONVERSATION_SUBJECT_PREFIX = "care_log_conversation:"


def conversation_subject_key(conversation_id: int) -> str:
    """The `user_notifications.subject_key` of a care thread's entries (notifications spec, rule 13)."""
    return f"{CONVERSATION_SUBJECT_PREFIX}{conversation_id}"


def entry_conversation_query(entry_id: int) -> Select:
    """The entry's thread, if it has one."""
    return (
        select(CareLogConversation)
        .where(CareLogConversation.care_log_entry_id == entry_id)
        .options(joinedload(CareLogConversation.resolved_by))
    )


def conversation_query(conversation_id: int) -> Select:
    """One thread with its entry (for the audience check) and the resolver."""
    return (
        select(CareLogConversation)
        .where(CareLogConversation.id == conversation_id)
        .options(joinedload(CareLogConversation.entry), joinedload(CareLogConversation.resolved_by))
    )


def comment_query(comment_id: int) -> Select:
    """One comment with its thread and the thread's entry."""
    return (
        select(CareLogConversationComment)
        .where(CareLogConversationComment.id == comment_id)
        .options(
            joinedload(CareLogConversationComment.conversation).joinedload(CareLogConversation.entry),
            joinedload(CareLogConversationComment.conversation).joinedload(CareLogConversation.resolved_by),
        )
    )


def lock_conversation_query(conversation_id: int) -> Select:
    return select(CareLogConversation.id).where(CareLogConversation.id == conversation_id).with_for_update()


def thread_comments_query(conversation_id: int) -> Select:
    """Comments oldest first, with the author's name."""
    return (
        select(
            CareLogConversationComment.id.label("id"),
            CareLogConversationComment.author_user_id.label("author_user_id"),
            CareLogConversationComment.author_member_id.label("author_member_id"),
            Member.name.label("author_name"),
            CareLogConversationComment.side.label("side"),
            CareLogConversationComment.body.label("body"),
            CareLogConversationComment.created_at.label("created_at"),
            CareLogConversationComment.edited_at.label("edited_at"),
            CareLogConversationComment.deleted_at.label("deleted_at"),
        )
        .join(Member, Member.id == CareLogConversationComment.author_member_id)
        .where(CareLogConversationComment.conversation_id == conversation_id)
        .order_by(CareLogConversationComment.created_at, CareLogConversationComment.id)
    )


def last_read_query(conversation_id: int, user_id: str) -> Select:
    return select(CareLogConversationRead.last_read_at).where(
        CareLogConversationRead.conversation_id == conversation_id,
        CareLogConversationRead.user_id == user_id,
    )


def newest_live_comment_query(conversation_id: int) -> Select:
    return (
        select(
            CareLogConversationComment.id.label("id"),
            CareLogConversationComment.created_at.label("created_at"),
            CareLogConversationComment.side.label("side"),
            CareLogConversationComment.author_user_id.label("author_user_id"),
        )
        .where(
            CareLogConversationComment.conversation_id == conversation_id,
            CareLogConversationComment.deleted_at.is_(None),
        )
        .order_by(CareLogConversationComment.created_at.desc(), CareLogConversationComment.id.desc())
        .limit(1)
    )


def entry_summaries_query(entry_ids: Collection[int], user_id: str) -> Select:
    """The threads of these entries with the live comment count and the caller's `last_read_at`."""
    comment_count = (
        select(func.count(CareLogConversationComment.id))
        .where(
            CareLogConversationComment.conversation_id == CareLogConversation.id,
            CareLogConversationComment.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    read = aliased(CareLogConversationRead)
    return (
        select(
            CareLogConversation.id.label("id"),
            CareLogConversation.care_log_entry_id.label("care_log_entry_id"),
            CareLogConversation.status.label("status"),
            comment_count.label("comment_count"),
            CareLogConversation.last_comment_at.label("last_comment_at"),
            CareLogConversation.last_comment_side.label("last_comment_side"),
            CareLogConversation.last_comment_user_id.label("last_comment_user_id"),
            read.last_read_at.label("last_read_at"),
        )
        .outerjoin(read, (read.conversation_id == CareLogConversation.id) & (read.user_id == user_id))
        .where(CareLogConversation.care_log_entry_id.in_(entry_ids))
    )


def participant_user_ids_query(conversation_id: int) -> Select:
    """Everyone with a live (not deleted) comment in the thread."""
    return (
        select(CareLogConversationComment.author_user_id)
        .where(
            CareLogConversationComment.conversation_id == conversation_id,
            CareLogConversationComment.deleted_at.is_(None),
        )
        .distinct()
    )


def first_comment_side_query(conversation_id: int) -> Select:
    """The side of the comment that started the thread, deleted or not (the "new" title's `startedBy`)."""
    return (
        select(CareLogConversationComment.side)
        .where(CareLogConversationComment.conversation_id == conversation_id)
        .order_by(CareLogConversationComment.created_at, CareLogConversationComment.id)
        .limit(1)
    )
