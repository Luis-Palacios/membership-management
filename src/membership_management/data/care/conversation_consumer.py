"""The consumer of `care_log_conversation.comment_added` (care-sharing spec, Part 2, rules 25-27): who
hears about a comment, and what they are sent, handed to `notifications/`. Never reads channel
preferences. The event itself is written by `conversation_notifications.py`."""

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.conversation_notifications import (
    CATEGORY,
    TEMPLATE_NEW,
    TEMPLATE_REPLY,
)
from membership_management.data.care.conversation_queries import (
    conversation_subject_key,
    first_comment_side_query,
    participant_user_ids_query,
)
from membership_management.data.care.models import (
    CareLogConversationComment,
    CareLogEntry,
    CareLogEntryShare,
    CareLogEntryShareRecipient,
    CareLogStatus,
)
from membership_management.data.care.queries import care_log_entry_visible_query
from membership_management.data.care.services import participant_viewer
from membership_management.data.members.models import Member
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.small_groups.access_rules import Perms, holds
from membership_management.data.small_groups.models import ConversationSide
from membership_management.data.tenancy import current_church
from membership_management.notifications.config import notification_settings
from membership_management.notifications.deliveries import (
    NotificationRequest,
    clip_name,
    create_deliveries,
)
from membership_management.notifications.entries import EntryRequest, EntryResult, create_entries
from membership_management.notifications.push import push_requests

_NAME_LIMIT = 200

Reason = Literal["onEntry", "commented", "elder"]
# Rule 25: when someone qualifies twice, the first of these wins.
_REASON_RANK: dict[Reason, int] = {"onEntry": 0, "commented": 1, "elder": 2}


def _live_entry(session: Session, comment: CareLogConversationComment) -> CareLogEntry | None:
    """The comment's entry while a thread still makes sense: not deleted, done, outside a care."""
    entry = session.get(CareLogEntry, comment.conversation.care_log_entry_id)
    if (
        entry is None
        or entry.deleted_at is not None
        or entry.status != CareLogStatus.DONE
        or entry.care_case_id is not None
    ):
        return None
    return entry


def _on_entry_user_ids(session: Session, entry: CareLogEntry) -> set[str]:
    """The entry's author and its participants' linked users."""
    users = {entry.author_user_id}
    member_ids = [p.member_id for p in entry.participants]
    if member_ids:
        users |= {
            user_id
            for user_id in session.scalars(select(Member.user_id).where(Member.id.in_(member_ids)))
            if user_id is not None
        }
    return users


def _share_recipient_user_ids(session: Session, entry_id: int) -> set[str]:
    """The entry's share recipients (Part 1, rule 10)."""
    return set(
        session.scalars(
            select(CareLogEntryShareRecipient.user_id)
            .join(CareLogEntryShare, CareLogEntryShare.id == CareLogEntryShareRecipient.share_id)
            .where(CareLogEntryShare.care_log_entry_id == entry_id)
        )
    )


def candidate_user_ids(
    session: Session, payload: Mapping[str, Any], _possible_watchers: Collection[str]
) -> frozenset[str]:
    """Everyone this event could notify, for the one permissions lookup before its transaction: a
    superset, never the commenter. Empty when the comment is gone or deleted, or the entry no longer
    takes a thread."""
    comment = session.get(CareLogConversationComment, payload["commentId"])
    if comment is None or comment.deleted_at is not None:
        return frozenset()
    entry = _live_entry(session, comment)
    if entry is None:
        return frozenset()
    users = _on_entry_user_ids(session, entry)
    users |= set(session.scalars(participant_user_ids_query(comment.conversation_id)))
    # Share recipients only hear leaders'-side comments (rule 25), and not the one a share's message wrote
    # (the share's own notification tells them).
    if comment.side == "leaders" and not payload.get("fromShare"):
        users |= _share_recipient_user_ids(session, entry.id)
    users.discard(comment.author_user_id)
    return frozenset(users)


def choose_recipients(
    *,
    side: ConversationSide,
    author_user_id: str,
    on_entry: Collection[str],
    commenters: Collection[str],
    share_recipients: Collection[str],
    readers: Collection[str],
) -> dict[str, Reason]:
    """Rule 25: who hears about a comment, and why. The entry's author and participants and everyone who
    commented, plus the share's recipients for a leaders'-side comment; never the commenter, only those
    who can still read the entry (`readers`)."""
    wanted: list[tuple[str, Reason]] = [(u, "onEntry") for u in on_entry]
    wanted += [(u, "commented") for u in commenters]
    if side == "leaders":
        wanted += [(u, "elder") for u in share_recipients]
    chosen: dict[str, Reason] = {}
    for user_id, reason in wanted:
        if user_id == author_user_id or user_id not in readers:
            continue
        if user_id not in chosen or _REASON_RANK[reason] < _REASON_RANK[chosen[user_id]]:
            chosen[user_id] = reason
    return chosen


def readers_of_entry(session: Session, perms_by_user: Mapping[str, Perms], entry_id: int) -> frozenset[str]:
    """Rule 25: who may still read the entry's thread, by the API's own functions: `careLog: view` (the
    thread's route) and `care_log_entry_visible_query` (the entry's audience), each with their own
    permissions and the groups they lead today. A user missing from `perms_by_user` never reads."""
    if not perms_by_user:
        return frozenset()
    member_of: dict[str, int] = {
        user_id: member_id
        for user_id, member_id in session.execute(
            select(Member.user_id, Member.id).where(Member.user_id.in_(list(perms_by_user)))
        )
    }
    readers: set[str] = set()
    for user_id, perms in perms_by_user.items():
        if not holds(perms, "careLog", "view"):
            continue
        member_id = member_of.get(user_id)
        viewer = (
            participant_viewer(session, perms, user_id, member_id)
            if member_id is not None
            # Unlinked: the same scopes `api/care_access.care_context` gives them (no led groups).
            else CareLogViewer(
                user_id=user_id,
                sees_all=holds(perms, "careLog", "all"),
                can_view=True,
                members_full=holds(perms, "members", "all"),
                member_group_ids=None if holds(perms, "smallGroups", "all") else frozenset(),
                guests_full=holds(perms, "guests", "all"),
                guest_group_ids=frozenset(),
                care_all=holds(perms, "care", "all"),
                care_view=holds(perms, "care", "view"),
            )
        )
        if session.scalar(care_log_entry_visible_query(viewer, entry_id)) is not None:
            readers.add(user_id)
    return frozenset(readers)


# Rule 26, as the report conversations' (`conversation_notifications._THROTTLE`) over the care tables:
# one notification per thread per person until they open it, atomically.
_THROTTLE = text("""
    INSERT INTO care_log_conversation_notify_state AS s
        (church_id, user_id, conversation_id, last_notified_at)
    SELECT CAST(:church_id AS varchar), u, :conversation_id, :occurred_at
    FROM unnest(CAST(:user_ids AS varchar[])) AS u
    WHERE coalesce((SELECT r.last_read_at FROM care_log_conversation_reads r
                    WHERE r.church_id = :church_id AND r.user_id = u
                      AND r.conversation_id = :conversation_id),
                   '-infinity') < :occurred_at
    ORDER BY u
    ON CONFLICT (user_id, conversation_id) DO UPDATE SET last_notified_at = excluded.last_notified_at
    WHERE s.last_notified_at
          <= coalesce((SELECT r.last_read_at FROM care_log_conversation_reads r
                       WHERE r.church_id = s.church_id AND r.user_id = s.user_id
                         AND r.conversation_id = s.conversation_id),
                      '-infinity')
    RETURNING user_id
""")


def pass_throttle(
    session: Session, conversation_id: int, user_ids: Collection[str], occurred_at: datetime
) -> frozenset[str]:
    """Rule 26: the users who may be notified about this comment, claimed atomically (sorted, so two
    events in one thread lock rows in the same order)."""
    if not user_ids:
        return frozenset()
    result = session.execute(
        _THROTTLE,
        {
            "church_id": current_church().id,
            "conversation_id": conversation_id,
            "occurred_at": occurred_at,
            "user_ids": sorted(user_ids),
        },
    )
    return frozenset(result.scalars())


def process_comment_added(session: Session, event: OutboxEvent, perms_by_user: Mapping[str, Perms]) -> int:
    """The consumer, inside the event's transaction (after its fence). `perms_by_user` is the pinned
    snapshot for this event's candidates (`candidate_user_ids`): anyone missing from it can't read, so
    nobody is added here. A comment gone or deleted, or an entry that no longer takes a thread, gives
    nothing. Returns the deliveries created."""
    payload = event.payload
    comment = session.get(CareLogConversationComment, payload["commentId"])
    if comment is None or comment.deleted_at is not None:
        return 0
    entry = _live_entry(session, comment)
    if entry is None:
        return 0
    conversation = comment.conversation
    chosen = choose_recipients(
        side=comment.side,
        author_user_id=comment.author_user_id,
        on_entry=_on_entry_user_ids(session, entry),
        commenters=set(session.scalars(participant_user_ids_query(conversation.id))),
        share_recipients=set() if payload.get("fromShare") else _share_recipient_user_ids(session, entry.id),
        readers=readers_of_entry(session, perms_by_user, entry.id),
    )
    allowed = pass_throttle(session, conversation.id, chosen, datetime.fromisoformat(payload["occurredAt"]))
    if not allowed:
        return 0
    path = f"/care-log/{entry.id}"
    template = TEMPLATE_NEW if payload["startsThread"] else TEMPLATE_REPLY
    first_side = session.scalar(first_comment_side_query(conversation.id))
    common = {
        "actorName": clip_name(comment.author.name, _NAME_LIMIT),
        "kind": entry.kind.value,
        "occurredOn": entry.occurred_on.isoformat(),
        "startedBy": "elders" if first_side == "elders" else "leaders",
    }
    data_by_user = {user_id: {**common, "reason": chosen[user_id]} for user_id in sorted(allowed)}
    # The in-app entry (notifications spec, rule 5): the same recipients, before any email preference.
    entries: dict[str, EntryResult] = {}
    if (
        notification_settings.in_app_notifications_enabled
        and notification_settings.care_log_conversation_notifications_enabled
    ):
        entries = create_entries(
            session,
            event.id,
            [
                EntryRequest(
                    user_id=user_id,
                    category=CATEGORY,
                    template=template,
                    data=data,
                    path=path,
                    subject_key=conversation_subject_key(conversation.id),
                )
                for user_id, data in data_by_user.items()
            ],
        )
    requests = [
        NotificationRequest(
            recipient_user_id=user_id,
            category=CATEGORY,
            channel="email",
            template=template,
            payload={"recipientUserId": user_id, "template": template, "data": data, "path": path},
            not_after=event.expires_at,
        )
        for user_id, data in data_by_user.items()
    ]
    # Push (notifications rule 5): one more delivery per recipient, same template, data and path.
    if notification_settings.push_enabled_for(
        notification_settings.care_log_conversation_notifications_enabled
    ):
        requests += push_requests(requests, entries)
    return create_deliveries(session, event.id, requests)
