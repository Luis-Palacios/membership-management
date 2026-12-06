"""Care log conversations (care-sharing spec, Part 2, rules 16-22): the discussion of one done care log
entry outside a care. The same rules as report conversations (conversations rules 5-12, 17), applied to
these tables; the inbox side is in `conversation_inbox.py`."""

from collections.abc import Collection
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import Row, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from membership_management.data.care.conversation_notifications import comment_added_event
from membership_management.data.care.conversation_queries import (
    comment_query,
    conversation_query,
    conversation_subject_key,
    entry_conversation_query,
    entry_summaries_query,
    last_read_query,
    lock_conversation_query,
    newest_live_comment_query,
    thread_comments_query,
)
from membership_management.data.care.errors import CareLogInvalidError, EntryGoneError
from membership_management.data.care.models import (
    CareLogConversation,
    CareLogConversationComment,
    CareLogConversationCommentRevision,
    CareLogConversationRead,
    CareLogEntry,
    CareLogStatus,
)
from membership_management.data.small_groups.conversation_services import (
    CommentDeletedError,
    NotYourCommentError,
    StaleThreadError,
)
from membership_management.data.small_groups.models import ConversationSide, ConversationStatus
from membership_management.data.small_groups.results import (
    CommentAuthor,
    ConversationComment,
    ConversationMember,
    ConversationThread,
)
from membership_management.notifications.config import notification_settings
from membership_management.notifications.entries import mark_subjects_read


class InsideCareError(Exception):
    """The entry is inside a care: its stream is the discussion (rule 17), no thread: 409 `inside_care`."""


class NoConversationError(Exception):
    """The entry has no thread yet: 404 `no_conversation`."""


class ConversationRaceError(Exception):
    """Two requests kept creating the same thread at once: 409, try again."""


class HasConversationError(Exception):
    """Moving an entry that has a thread into a care (rule 17): 409 `has_conversation`."""


def needs_reply(status: str, last_comment_side: str, my_side: ConversationSide) -> bool:
    """Conversations rule 12: open, and the latest comment is on the other side from the caller."""
    return status == "open" and last_comment_side != my_side


def is_unread(
    last_comment_user_id: str, last_comment_at: datetime, last_read_at: datetime | None, user_id: str
) -> bool:
    """Conversations rule 11: the newest comment is someone else's and newer than the caller's last read."""
    return last_comment_user_id != user_id and (last_read_at is None or last_read_at < last_comment_at)


def has_conversation(session: Session, entry_id: int) -> bool:
    """Whether the entry has a thread (any state, any comments)."""
    return bool(session.scalar(select(exists().where(CareLogConversation.care_log_entry_id == entry_id))))


def get_entry_conversation(session: Session, entry_id: int) -> CareLogConversation | None:
    return session.scalars(entry_conversation_query(entry_id)).one_or_none()


def get_conversation(session: Session, conversation_id: int) -> CareLogConversation | None:
    return session.scalars(conversation_query(conversation_id)).one_or_none()


def get_comment(session: Session, comment_id: int) -> CareLogConversationComment | None:
    return session.scalars(comment_query(comment_id)).one_or_none()


class EntryConversationSummary(NamedTuple):
    """What `CareLogEntrySchema.conversation` shows: the row indicators for the caller."""

    id: int
    status: ConversationStatus
    comment_count: int
    unread: bool
    needs_my_reply: bool


def _summary(row: Row, user_id: str, my_side: ConversationSide) -> EntryConversationSummary:
    return EntryConversationSummary(
        id=row.id,
        status=row.status,
        comment_count=row.comment_count,
        unread=is_unread(row.last_comment_user_id, row.last_comment_at, row.last_read_at, user_id),
        needs_my_reply=needs_reply(row.status, row.last_comment_side, my_side),
    )


def summaries_for_entries(
    session: Session, entry_ids: Collection[int], user_id: str, my_side: ConversationSide
) -> dict[int, EntryConversationSummary]:
    """The threads of these entries by entry id, in one query. An entry with no thread is absent."""
    if not entry_ids:
        return {}
    return {
        row.care_log_entry_id: _summary(row, user_id, my_side)
        for row in session.execute(entry_summaries_query(entry_ids, user_id))
    }


def build_thread(session: Session, conversation: CareLogConversation, user_id: str) -> ConversationThread:
    """The thread as the caller sees it: deleted comments are stubs and their text is never read out."""
    last_read_at = session.scalar(last_read_query(conversation.id, user_id))
    comments: list[ConversationComment] = []
    first_unread: int | None = None
    for row in session.execute(thread_comments_query(conversation.id)):
        deleted = row.deleted_at is not None
        if (
            first_unread is None
            and not deleted
            and row.author_user_id != user_id
            and (last_read_at is None or row.created_at > last_read_at)
        ):
            first_unread = row.id
        comments.append(
            ConversationComment(
                id=row.id,
                author=CommentAuthor(member_id=row.author_member_id, name=row.author_name, side=row.side),
                body=None if deleted else row.body,
                created_at=row.created_at,
                edited_at=None if deleted else row.edited_at,
                deleted=deleted,
                mine=row.author_user_id == user_id,
            )
        )
    resolved_by = conversation.resolved_by
    return ConversationThread(
        id=conversation.id,
        member_id=None,
        member_name=None,
        guest_id=None,
        person=None,
        section=None,
        status=conversation.status,
        resolved_by=ConversationMember(member_id=resolved_by.id, name=resolved_by.name)
        if resolved_by is not None
        else None,
        resolved_at=conversation.resolved_at,
        first_unread_comment_id=first_unread,
        comments=comments,
        care_log_entry_id=conversation.care_log_entry_id,
    )


def _db_now(session: Session) -> datetime:
    """The database clock (`clock_timestamp()`, so a request that waited for a lock stamps after the one
    it queued behind), as in the report conversations."""
    return session.execute(select(func.clock_timestamp())).scalar_one()


def _upsert_read(session: Session, conversation_id: int, user_id: str, at: datetime) -> None:
    stmt = insert(CareLogConversationRead).values(
        user_id=user_id, conversation_id=conversation_id, last_read_at=at
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CareLogConversationRead.user_id, CareLogConversationRead.conversation_id],
            # Never backwards: two requests can read the clock in one order and commit in the other.
            set_={
                "last_read_at": func.greatest(
                    CareLogConversationRead.last_read_at, stmt.excluded.last_read_at
                )
            },
        )
    )


def mark_read(session: Session, conversation_id: int, user_id: str) -> None:
    """Upsert the caller's `last_read_at` to now. While the in-app list is on, also marks the caller's
    entries about this thread read, in the same transaction (notifications spec, rule 13)."""
    _upsert_read(session, conversation_id, user_id, _db_now(session))
    if notification_settings.in_app_notifications_enabled:
        mark_subjects_read(session, user_id, [conversation_subject_key(conversation_id)])
    session.commit()


def _lock(session: Session, conversation_id: int) -> None:
    """Serialise writers on one thread, so the denormalised columns can't be overwritten out of order."""
    session.execute(lock_conversation_query(conversation_id))


def _lock_and_refresh(session: Session, conversation: CareLogConversation) -> None:
    _lock(session, conversation.id)
    session.refresh(conversation)


def _lock_and_refresh_comment(session: Session, comment: CareLogConversationComment) -> None:
    _lock(session, comment.conversation_id)
    session.refresh(comment)
    session.refresh(comment.conversation)


def _sync_last_comment(session: Session, conversation: CareLogConversation) -> None:
    """Point `last_comment_*` at the newest non-deleted comment; `last_activity_at` never moves back
    (conversations rule 17)."""
    newest = session.execute(newest_live_comment_query(conversation.id)).first()
    if newest is not None:
        conversation.last_comment_at = newest.created_at
        conversation.last_comment_side = newest.side
        conversation.last_comment_user_id = newest.author_user_id


def _lock_commentable_entry(session: Session, entry_id: int) -> CareLogEntry:
    """Lock the entry's row and read it again (rules 17, 18): a thread is only written to a done entry
    that isn't deleted and isn't inside a care. Taken before the thread's lock, and by the move into a
    care before it looks for a thread, so a thread and a move can't both win."""
    entry = session.scalars(
        select(CareLogEntry)
        .where(CareLogEntry.id == entry_id, CareLogEntry.deleted_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if entry is None:
        raise EntryGoneError
    if entry.status != CareLogStatus.DONE:
        raise CareLogInvalidError("not_done", "Only a done entry can have a conversation.")
    if entry.care_case_id is not None:
        raise InsideCareError
    return entry


def _get_or_create(
    session: Session, entry_id: int, user_id: str, side: ConversationSide, now: datetime
) -> CareLogConversation:
    """The entry's thread, creating it when missing. A unique violation means someone else just created
    it: look again (once), then give up."""
    for _ in range(2):
        existing = get_entry_conversation(session, entry_id)
        if existing is not None:
            return existing
        try:
            with session.begin_nested():
                conversation = CareLogConversation(
                    care_log_entry_id=entry_id,
                    status="open",
                    created_by_user_id=user_id,
                    created_at=now,
                    last_comment_at=now,
                    last_comment_side=side,
                    last_comment_user_id=user_id,
                    last_activity_at=now,
                )
                session.add(conversation)
        except IntegrityError:
            continue
        return conversation
    raise ConversationRaceError


def _reopen(conversation: CareLogConversation) -> None:
    conversation.status = "open"
    conversation.resolved_by_user_id = None
    conversation.resolved_by_member_id = None
    conversation.resolved_at = None


def write_comment(
    session: Session,
    entry_id: int,
    *,
    user_id: str,
    author_member_id: int,
    side: ConversationSide,
    body: str,
    from_share: bool = False,
) -> tuple[CareLogConversation, int | None]:
    """Rules 17-21 in the caller's transaction (flushes, never commits): create the thread if needed,
    reopen it if resolved, add the comment and mark the thread read for the author. Returns the thread
    and the outbox event's id while comment notifications are on (for the fast path), else None.
    `from_share`: the comment is a share's message (its event skips the share's recipients)."""
    _lock_commentable_entry(session, entry_id)
    conversation = _get_or_create(session, entry_id, user_id, side, _db_now(session))
    session.flush()
    _lock_and_refresh(session, conversation)
    # Under the thread lock: is this the first comment ever written to the thread (deleted ones count)?
    starts_thread = not session.scalar(
        select(exists().where(CareLogConversationComment.conversation_id == conversation.id))
    )
    now = _db_now(session)
    comment = CareLogConversationComment(
        conversation_id=conversation.id,
        author_user_id=user_id,
        author_member_id=author_member_id,
        side=side,
        body=body,
        created_at=now,
    )
    session.add(comment)
    conversation.last_comment_at = now
    conversation.last_comment_side = side
    conversation.last_comment_user_id = user_id
    conversation.last_activity_at = now
    _reopen(conversation)
    _upsert_read(session, conversation.id, user_id, now)
    event_id = None
    if notification_settings.care_log_conversation_notifications_enabled:
        session.flush()  # comment.id, for the payload
        event = comment_added_event(comment, starts_thread=starts_thread, from_share=from_share)
        session.add(event)
        session.flush()  # event.id, for the fast path
        event_id = event.id
    session.flush()
    return conversation, event_id


def add_comment(
    session: Session,
    entry_id: int,
    *,
    user_id: str,
    author_member_id: int,
    side: ConversationSide,
    body: str,
) -> tuple[CareLogConversation, int | None]:
    """`write_comment`, committed."""
    conversation, event_id = write_comment(
        session, entry_id, user_id=user_id, author_member_id=author_member_id, side=side, body=body
    )
    session.commit()
    return conversation, event_id


def edit_comment(
    session: Session, comment: CareLogConversationComment, *, user_id: str, body: str
) -> CareLogConversation:
    """Conversations rule 8: the old text goes to a revision; `last_comment_at` doesn't move. Takes the
    thread lock and reloads the comment before checking `deleted_at`."""
    if comment.author_user_id != user_id:
        raise NotYourCommentError
    _lock_and_refresh_comment(session, comment)
    if comment.deleted_at is not None:
        raise CommentDeletedError
    now = _db_now(session)
    if body != comment.body:
        session.add(
            CareLogConversationCommentRevision(comment_id=comment.id, body=comment.body, replaced_at=now)
        )
        comment.body = body
        comment.edited_at = now
    session.commit()
    return comment.conversation


def delete_comment(
    session: Session, comment: CareLogConversationComment, *, user_id: str
) -> CareLogConversation:
    """Conversations rule 9: soft delete (idempotent); the denormalised fields follow the newest remaining
    comment."""
    if comment.author_user_id != user_id:
        raise NotYourCommentError
    conversation = comment.conversation
    _lock_and_refresh_comment(session, comment)
    if comment.deleted_at is None:
        comment.deleted_at = _db_now(session)
        session.flush()
        _sync_last_comment(session, conversation)
    session.commit()  # also when there was nothing to do: ends the transaction and releases the lock
    return conversation


def resolve(
    session: Session,
    conversation: CareLogConversation,
    *,
    user_id: str,
    member_id: int,
    last_comment_id: int | None,
) -> CareLogConversation:
    """Idempotent, as `small_groups.conversation_services.resolve`: a newer comment than the one the caller
    saw leaves the thread open and raises `StaleThreadError`."""
    _lock_and_refresh(session, conversation)
    if conversation.status != "resolved":
        newest = session.execute(newest_live_comment_query(conversation.id)).first()
        if (newest.id if newest is not None else None) != last_comment_id:
            session.rollback()  # nothing was changed; releases the lock
            raise StaleThreadError
        conversation.status = "resolved"
        conversation.resolved_by_user_id = user_id
        conversation.resolved_by_member_id = member_id
        conversation.resolved_at = _db_now(session)
    session.commit()
    return conversation


def reopen(session: Session, conversation: CareLogConversation) -> CareLogConversation:
    """Idempotent. Locks and reloads the thread first, for the same reason as `resolve`."""
    _lock_and_refresh(session, conversation)
    if conversation.status != "open":
        _reopen(conversation)
    session.commit()
    return conversation
