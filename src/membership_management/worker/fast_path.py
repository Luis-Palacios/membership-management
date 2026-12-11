"""The best-effort fast path (spec, *The worker*): right after a comment's (or a report submit's or
care share's) response, process that one event and send its deliveries, with its own DB sessions and
through the same claim code as the sweep (so they never race). Nothing depends on it: if it fails or
never runs, the sweep picks the event up after its head start."""

import logging

from membership_management.data.database import MembershipSessionLocal
from membership_management.data.tenancy import current_church
from membership_management.notifications.auth_server import AuthServerSender
from membership_management.notifications.sending import send_due_deliveries
from membership_management.worker.events import process_due_events

logger = logging.getLogger(__name__)


def run_fast_path(event_id: int) -> None:
    """A plain `def`: Starlette runs it in the thread pool after the response is sent, in the request's
    context, so it works for the church that wrote the event. Every exception is caught here, since one
    raised in a background task is otherwise only half-visible."""
    try:
        church = current_church()
        stats = process_due_events(MembershipSessionLocal, church, event_id=event_id)
        if stats.deliveries:  # none planned (throttled, deleted, already taken by the sweep): nothing to send
            send_due_deliveries(MembershipSessionLocal, AuthServerSender(), church, source_event_id=event_id)
    except Exception:
        logger.exception("email fast path failed for outbox event %s", event_id)
