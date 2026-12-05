"""Care log sharing notifications (care-sharing spec, Part 1, rules 9-15, *Contracts*).

Writes the `care_log_entry.shared` outbox event in the share's transaction, and processes it into
`care_log_entry_share_recipients`, in-app entries, email deliveries and push deliveries.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from membership_management.data.care.models import (
    CareLogEntry,
    CareLogEntryShare,
    CareLogEntryShareRecipient,
    CareLogStatus,
)
from membership_management.data.members.models import Member
from membership_management.data.outbox.models import OutboxEvent
from membership_management.notifications.config import notification_settings
from membership_management.notifications.deliveries import NotificationRequest, clip_name, create_deliveries
from membership_management.notifications.entries import EntryRequest, EntryResult, create_entries
from membership_management.notifications.push import push_requests

CARE_LOG_SHARED = "care_log_entry.shared"
CATEGORY = "care_log_share"
TEMPLATE = "care-log.shared"
ELDER_PERMISSION = ("careLog:all",)
SHARE_DEADLINE = timedelta(hours=24)
_NAME_LIMIT = 200


def care_log_shared_event(share: CareLogEntryShare, shared_at: datetime) -> OutboxEvent:
    """Outbox row for a newly shared care log entry (payload v1): no head start (`next_attempt_at = now`)."""
    return OutboxEvent(
        event_type=CARE_LOG_SHARED,
        schema_version=1,
        aggregate_type="care_log_entry",
        aggregate_id=share.care_log_entry_id,
        payload={
            "shareId": share.id,
            "careLogEntryId": share.care_log_entry_id,
            "sharedByUserId": share.shared_by_user_id,
            "occurredAt": shared_at.isoformat(),
        },
        created_at=shared_at,
        next_attempt_at=shared_at,
        expires_at=shared_at + SHARE_DEADLINE,
    )


def _active_done_entry(session: Session, entry_id: int) -> CareLogEntry | None:
    entry = session.get(CareLogEntry, entry_id)
    if entry is None or entry.deleted_at is not None or entry.status != CareLogStatus.DONE:
        return None
    return entry


def process_care_log_shared(
    session: Session, event: OutboxEvent, elder_user_ids: Collection[str]
) -> int:
    """Consumer for `care_log_entry.shared` inside the event's fenced transaction.

    If the entry is gone, deleted or no longer done, marks processed with no deliveries and leaves the
    share with no recipients. Otherwise resolves the snapshot of recipients (users with `careLog:all`
    linked to a member, minus the sharer and anyone the entry is about), writes
    `care_log_entry_share_recipients`, sets `recipients_resolved_at`, and hands in-app/email/push
    requests to `notifications/`.
    """
    share = session.get(CareLogEntryShare, event.payload["shareId"])
    if share is None:
        return 0
    entry = _active_done_entry(session, share.care_log_entry_id)
    if entry is None:
        return 0

    candidate_users = set(elder_user_ids) - {share.shared_by_user_id}
    about_member_ids = {p.member_id for p in entry.people if p.member_id is not None}
    recipients: list[tuple[str, int]] = []
    if candidate_users:
        rows = session.execute(
            select(Member.user_id, Member.id).where(Member.user_id.in_(candidate_users))
        ).all()
        recipients = [
            (user_id, member_id)
            for user_id, member_id in rows
            if user_id is not None and member_id not in about_member_ids
        ]

    if recipients:
        rows_to_insert = [
            {"share_id": share.id, "user_id": user_id, "member_id": member_id}
            for user_id, member_id in recipients
        ]
        session.execute(
            pg_insert(CareLogEntryShareRecipient)
            .values(rows_to_insert)
            .on_conflict_do_nothing(index_elements=["share_id", "user_id"])
        )
    share.recipients_resolved_at = func.now()
    if not recipients:
        return 0

    recipient_user_ids = sorted(user_id for user_id, _ in recipients)
    data: dict[str, Any] = {
        "actorName": clip_name(share.shared_by.name, _NAME_LIMIT),
        "kind": entry.kind.value,
        "occurredOn": entry.occurred_on.isoformat(),
        "reason": "elder",
    }
    path = f"/care-log/{entry.id}"
    subject_key = f"care_log_share:{entry.id}"

    entries: dict[str, EntryResult] = {}
    if (
        notification_settings.in_app_notifications_enabled
        and notification_settings.care_log_share_notifications_enabled
    ):
        entries = create_entries(
            session,
            event.id,
            [
                EntryRequest(
                    user_id=user_id,
                    category=CATEGORY,
                    template=TEMPLATE,
                    data=data,
                    path=path,
                    subject_key=subject_key,
                )
                for user_id in recipient_user_ids
            ],
        )

    requests = [
        NotificationRequest(
            recipient_user_id=user_id,
            category=CATEGORY,
            channel="email",
            template=TEMPLATE,
            payload={"recipientUserId": user_id, "template": TEMPLATE, "data": data, "path": path},
            not_after=event.expires_at,
        )
        for user_id in recipient_user_ids
    ]
    if notification_settings.push_enabled_for(notification_settings.care_log_share_notifications_enabled):
        requests += push_requests(requests, entries)
    return create_deliveries(session, event.id, requests)
