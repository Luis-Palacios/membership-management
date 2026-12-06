"""Care log conversations' side of the comment notifications (care-sharing spec, Part 2, rules 25-29): the
event a new comment writes (the consumer that turns it into notification requests is
`conversation_consumer.py`)."""

from datetime import timedelta

from membership_management.data.care.models import CareLogConversationComment
from membership_management.data.outbox.models import OutboxEvent

COMMENT_ADDED = "care_log_conversation.comment_added"
# The notifications/ category: one preference ("Care conversations") covers both templates.
CATEGORY = "care_log_conversation"
TEMPLATE_NEW = "care-log-conversation.new"
TEMPLATE_REPLY = "care-log-conversation.reply"
# The fast path's head start: the sweep leaves a new event alone this long (as for report comments).
HEAD_START = timedelta(seconds=60)
# One deadline per comment; its deliveries inherit it.
EMAIL_DEADLINE = timedelta(hours=24)


def comment_added_event(
    comment: CareLogConversationComment, *, starts_thread: bool, from_share: bool = False
) -> OutboxEvent:
    """The outbox row for a new comment (payload v1): ids and facts only, never the text. `occurredAt`
    is the comment's `created_at` exactly, the value the throttle compares with `last_read_at`.
    `fromShare` (present only when true, an additive field) marks the first comment a share's message
    wrote: the share's own notification tells its recipients, so this one skips them."""
    occurred_at = comment.created_at
    payload: dict[str, object] = {
        "conversationId": comment.conversation_id,
        "commentId": comment.id,
        "side": comment.side,
        "authorUserId": comment.author_user_id,
        "startsThread": starts_thread,
        "occurredAt": occurred_at.isoformat(),
    }
    if from_share:
        payload["fromShare"] = True
    return OutboxEvent(
        event_type=COMMENT_ADDED,
        schema_version=1,
        aggregate_type="care_log_conversation",
        aggregate_id=comment.conversation_id,
        payload=payload,
        created_at=occurred_at,
        next_attempt_at=occurred_at + HEAD_START,
        expires_at=occurred_at + EMAIL_DEADLINE,
    )
