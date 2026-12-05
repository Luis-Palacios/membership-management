"""Processing due outbox events (spec, *Processing and sending*, *Candidate snapshot*).

Per batch: claim (own transaction) → read each event's candidates (read-only) → one permissions
lookup for all of them, no DB transaction open → each event in its own transaction, whose first
statement is the fence. A failed lookup is transient for every claimed event: nothing is processed on
partial data. An exception while processing rolls the event's transaction back (throttle rows and the
fence included) and is recorded in a second short, fenced transaction.
"""

import logging
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import Table, func, select
from sqlalchemy.orm import Session, sessionmaker

from membership_management.data.care import share_notifications as care_sharing
from membership_management.data.claiming import (
    Claimed,
    claim,
    fenced_update,
    record_exception,
    record_transient,
    release,
)
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.small_groups import conversation_notifications as conversations
from membership_management.data.small_groups import report_reminder_notifications as reminders
from membership_management.data.small_groups import report_submitted_notifications as submitted
from membership_management.data.small_groups.access_rules import Perms
from membership_management.notifications.auth_server import (
    AuthServerUnavailable,
    permissions_for,
    users_with_permissions,
)

logger = logging.getLogger(__name__)

EVENTS = cast("Table", OutboxEvent.__table__)


@dataclass(frozen=True)
class _Consumer:
    """A domain consumer: the payload version it reads, its candidate snapshot (read-only, before the
    permissions lookup) and its processing step (inside the event's fenced transaction)."""

    schema_version: int
    candidates: Callable[[Session, Mapping[str, Any], Collection[str]], frozenset[str]]
    process: Callable[[Session, OutboxEvent, Mapping[str, Perms], Collection[str]], int]


# The event types this worker understands: each one's consumer, picked by `event_type`.
_KNOWN = {
    conversations.COMMENT_ADDED: _Consumer(
        schema_version=1,
        candidates=conversations.candidate_user_ids,
        process=conversations.process_comment_added,
    ),
    submitted.REPORT_SUBMITTED: _Consumer(
        schema_version=1,
        candidates=submitted.candidate_user_ids,
        process=submitted.process_report_submitted,
    ),
    reminders.REMINDER_DUE: _Consumer(
        schema_version=1,
        candidates=reminders.candidate_user_ids,
        process=reminders.process_report_reminder,
    ),
    care_sharing.CARE_LOG_SHARED: _Consumer(
        schema_version=1,
        candidates=lambda _session, _payload, _watchers: frozenset(),
        process=lambda _session, _event, _perms, _watchers: 0,
    ),
}


def _consumer(event: OutboxEvent) -> _Consumer | None:
    consumer = _KNOWN.get(event.event_type)
    return consumer if consumer is not None and consumer.schema_version == event.schema_version else None


@dataclass
class EventStats:
    claimed: int = 0  # every row the claim returned (a full batch means more may be due)
    processed: int = 0
    deliveries: int = 0
    transient: int = 0
    failed: int = 0  # exceptions in our code
    dead: int = 0
    expired: int = 0
    released: int = 0  # handed back unworked on shutdown
    lost: int = 0

    def did_something(self) -> bool:
        return any(vars(self).values())


def process_due_events(
    sessions: sessionmaker[Session],
    possible_watchers: Collection[str],
    *,
    event_id: int | None = None,
    stop: threading.Event | None = None,
) -> EventStats:
    """One batch of due events. `event_id` is the fast path: that one event, only while still
    `pending` and ignoring its head start, so it never takes a row the sweep holds. `stop` is
    checked between events: once set, the rest of the batch is released (shutdown)."""
    with sessions() as session:
        if event_id is None:
            result = claim(session, EVENTS, "processing")
        else:
            result = claim(
                session,
                EVENTS,
                "processing",
                where=[EVENTS.c.id == event_id],
                due_only=False,
                statuses=("pending",),
            )
        session.commit()
    stats = EventStats(
        claimed=len(result.claimed) + result.expired + result.dead, expired=result.expired, dead=result.dead
    )
    if not result.claimed:
        return stats

    # The candidate snapshot, read-only. One bad event (a malformed payload, a DB error) is recorded on
    # its own row and skipped: it must not leave the rest of the batch stuck in `processing` until the
    # lease runs out, burning their attempts toward the poison cap with it.
    candidates: dict[int, frozenset[str]] = {}
    event_types: dict[int, str] = {}
    unknown: list[Claimed] = []
    broken: list[tuple[Claimed, str]] = []
    with sessions() as session:
        ids = [r.id for r in result.claimed]
        events = {e.id: e for e in session.scalars(select(OutboxEvent).where(EVENTS.c.id.in_(ids)))}
        for row in result.claimed:
            event = events[row.id]
            event_types[row.id] = event.event_type
            consumer = _consumer(event)
            if consumer is None:
                unknown.append(row)
                continue
            try:
                candidates[row.id] = consumer.candidates(session, event.payload, possible_watchers)
            except Exception as exc:
                session.rollback()  # a DB error aborts the transaction; the next event needs a fresh one
                logger.exception("outbox event %s: reading its candidates raised", row.id)
                broken.append((row, type(exc).__name__))

    if broken:
        with sessions() as session:
            for row, error in broken:
                if record_exception(session, EVENTS, row, error):
                    stats.failed += 1
                else:
                    stats.lost += 1
            session.commit()

    if unknown:
        with sessions() as session:
            for row in unknown:
                logger.error("outbox event %s: unknown type or schema version", row.id)
                ok = fenced_update(session, EVENTS, row, status="dead", last_error="unknown event type")
                stats.dead += ok
            session.commit()
    known = [row for row in result.claimed if row.id in candidates]

    # One lookup for the whole batch, outside any transaction.
    needs_elders = any(event_types.get(row.id) == care_sharing.CARE_LOG_SHARED for row in known)
    elders: list[str] = []
    try:
        needed_perms = set().union(*candidates.values())
        perms = permissions_for(needed_perms) if needed_perms else {}
        if needs_elders:
            elders = users_with_permissions(care_sharing.ELDER_PERMISSION)
    except AuthServerUnavailable as exc:
        with sessions() as session:
            for row in known:
                stats.transient += record_transient(session, EVENTS, row, f"permissions: {exc.args[0]}")
            session.commit()
        return stats

    for index, row in enumerate(known):
        if stop is not None and stop.is_set():
            with sessions() as session:
                stats.released += sum(release(session, EVENTS, r) for r in known[index:])
                session.commit()
            break
        # Exactly this event's candidates: nobody else's permissions can reach its rules.
        event_perms = {u: perms[u] for u in candidates[row.id] if u in perms}
        _process_one(sessions, row, event_perms, possible_watchers, elders, stats)
    return stats


def _process_one(
    sessions: sessionmaker[Session],
    row: Claimed,
    perms: dict[str, Perms],
    possible_watchers: Collection[str],
    elders: Collection[str],
    stats: EventStats,
) -> None:
    with sessions() as session:
        try:
            # The fence, first: marks it processed if we still hold the lease, and locks the row so no
            # other task can work it while this transaction runs. Rolled back with everything else.
            done = {"status": "processed", "processed_at": func.now(), "last_error": None}
            if not fenced_update(session, EVENTS, row, **done):
                session.rollback()
                stats.lost += 1
                logger.warning("outbox event %s: lease lost before processing", row.id)
                return
            event = session.get_one(OutboxEvent, row.id)
            if event.event_type == care_sharing.CARE_LOG_SHARED and event.schema_version == 1:
                stats.deliveries += care_sharing.process_care_log_shared(session, event, elders)
            else:
                consumer = _consumer(event)
                if consumer is None:  # checked before the lookup; the row's type can't change since
                    raise ValueError("unknown event type")
                stats.deliveries += consumer.process(session, event, perms, possible_watchers)
            session.commit()
            stats.processed += 1
        except Exception as exc:
            session.rollback()
            logger.exception("outbox event %s: processing raised", row.id)
            error = type(exc).__name__
        else:
            return
    with sessions() as session:
        if record_exception(session, EVENTS, row, error):
            stats.failed += 1
        else:
            stats.lost += 1
        session.commit()
