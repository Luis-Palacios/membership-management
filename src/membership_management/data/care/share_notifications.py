"""Care log sharing notifications (care-sharing spec, Part 1, rules 9-15, *Contracts*).

Writes the `care_log_entry.shared` outbox event in the share's transaction, and (Stage 4) processes it
into `care_log_entry_share_recipients`, in-app entries, email deliveries and push deliveries.
"""

from datetime import datetime, timedelta

from membership_management.data.care.models import CareLogEntryShare
from membership_management.data.outbox.models import OutboxEvent

CARE_LOG_SHARED = "care_log_entry.shared"
CATEGORY = "care_log_share"
TEMPLATE = "care-log.shared"
ELDER_PERMISSION = ("careLog:all",)
SHARE_DEADLINE = timedelta(hours=24)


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
