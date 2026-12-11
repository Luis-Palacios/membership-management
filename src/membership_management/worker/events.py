"""Processing due outbox events (spec, *Processing and sending*, *Candidate snapshot*).

Per batch: claim (own transaction) → read event headers (read-only) → fetch watchers if needed (no
DB transaction) → read each event's candidates (read-only) → permissions & elder lookups (no DB
transaction, each isolated to the events that need it) → each event in its own transaction, whose
first statement is the fence. An exception while processing rolls the event's transaction back
(throttle rows and the fence included) and is recorded in a second short, fenced transaction.
"""

import logging
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import Table, func, select
from sqlalchemy.orm import Session, sessionmaker

from membership_management.data.care import conversation_consumer as care_conversations
from membership_management.data.care import conversation_notifications as care_conversation_events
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
from membership_management.data.tenancy import ChurchContext, use_church
from membership_management.notifications.auth_server import (
    AuthServerUnavailable,
    permissions_for,
    users_with_permissions,
)

logger = logging.getLogger(__name__)

EVENTS = cast("Table", OutboxEvent.__table__)


@dataclass(frozen=True)
class _EventContext:
    """Lookups fetched outside any DB transaction for the batch."""

    perms: Mapping[str, Perms]
    possible_watchers: Collection[str]
    elder_user_ids: Collection[str]
    care_all_user_ids: Collection[str]


@dataclass(frozen=True)
class _Consumer:
    """A domain consumer: the payload version it reads, its candidate snapshot (read-only, before the
    permissions lookup) and its processing step (inside the event's fenced transaction)."""

    schema_version: int
    needs_watchers: bool
    candidates: Callable[[Session, Mapping[str, Any], Collection[str]], frozenset[str]]
    process: Callable[[Session, OutboxEvent, _EventContext], int]


# The event types this worker understands: each one's consumer, picked by `event_type`.
_KNOWN = {
    conversations.COMMENT_ADDED: _Consumer(
        schema_version=1,
        needs_watchers=True,
        candidates=conversations.candidate_user_ids,
        process=lambda s, e, ctx: conversations.process_comment_added(s, e, ctx.perms, ctx.possible_watchers),
    ),
    submitted.REPORT_SUBMITTED: _Consumer(
        schema_version=1,
        needs_watchers=True,
        candidates=submitted.candidate_user_ids,
        process=lambda s, e, ctx: submitted.process_report_submitted(s, e, ctx.perms, ctx.possible_watchers),
    ),
    reminders.REMINDER_DUE: _Consumer(
        schema_version=1,
        needs_watchers=True,
        candidates=reminders.candidate_user_ids,
        process=lambda s, e, ctx: reminders.process_report_reminder(s, e, ctx.perms, ctx.possible_watchers),
    ),
    care_conversation_events.COMMENT_ADDED: _Consumer(
        schema_version=1,
        needs_watchers=False,
        candidates=care_conversations.candidate_user_ids,
        process=lambda s, e, ctx: care_conversations.process_comment_added(s, e, ctx.perms),
    ),
    care_sharing.CARE_LOG_SHARED: _Consumer(
        schema_version=1,
        needs_watchers=False,
        candidates=lambda _s, _p, _w: frozenset(),
        process=lambda s, e, ctx: care_sharing.process_care_log_shared(
            s, e, ctx.elder_user_ids, ctx.care_all_user_ids
        ),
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


def _record_transient_for(
    sessions: sessionmaker[Session], rows: Collection[Claimed], reason: str, stats: EventStats
) -> None:
    if not rows:
        return
    with sessions() as session:
        for row in rows:
            stats.transient += record_transient(session, EVENTS, row, reason)
        session.commit()


def process_due_events(
    sessions: sessionmaker[Session],
    church: ChurchContext,
    possible_watchers: Collection[str] | None = None,
    *,
    event_id: int | None = None,
    stop: threading.Event | None = None,
) -> EventStats:
    """One batch of one church's due events (multi-tenancy spec, rule 29: the worker runs church by
    church, each event handled with its church set). `event_id` is the fast path: that one event, only
    while still `pending` and ignoring its head start, so it never takes a row the sweep holds. `stop`
    is checked between events: once set, the rest of the batch is released (shutdown)."""
    with use_church(church):
        return _process_due_events(sessions, church.id, possible_watchers, event_id=event_id, stop=stop)


def _process_due_events(
    sessions: sessionmaker[Session],
    church_id: str,
    possible_watchers: Collection[str] | None,
    *,
    event_id: int | None,
    stop: threading.Event | None,
) -> EventStats:
    with sessions() as session:
        if event_id is None:
            result = claim(session, EVENTS, "processing", church_id=church_id)
        else:
            result = claim(
                session,
                EVENTS,
                "processing",
                church_id=church_id,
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

    unknown: list[Claimed] = []
    consumers: dict[int, _Consumer] = {}
    event_types: dict[int, str] = {}
    with sessions() as session:
        ids = [r.id for r in result.claimed]
        events = {e.id: e for e in session.scalars(select(OutboxEvent).where(EVENTS.c.id.in_(ids)))}
        for row in result.claimed:
            event = events[row.id]
            event_types[row.id] = event.event_type
            consumer = _consumer(event)
            if consumer is None:
                unknown.append(row)
            else:
                consumers[row.id] = consumer

    if unknown:
        with sessions() as session:
            for row in unknown:
                logger.error("outbox event %s: unknown type or schema version", row.id)
                ok = fenced_update(session, EVENTS, row, status="dead", last_error="unknown event type")
                stats.dead += ok
            session.commit()

    eligible = [row for row in result.claimed if row.id in consumers]
    if not eligible:
        return stats

    # Fetch watchers only if the fast path (or a caller) didn't pass them AND an event needs them.
    watcher_rows = [row for row in eligible if consumers[row.id].needs_watchers]
    if possible_watchers is None and watcher_rows:
        try:
            possible_watchers = users_with_permissions(church_id, conversations.WATCHER_PERMISSIONS)
        except AuthServerUnavailable as exc:
            _record_transient_for(sessions, watcher_rows, f"watchers: {exc.args[0]}", stats)
            watcher_ids = {r.id for r in watcher_rows}
            eligible = [row for row in eligible if row.id not in watcher_ids]
            if not eligible:
                return stats
    watchers_resolved: Collection[str] = possible_watchers or ()

    # The candidate snapshot, read-only. One bad event (a malformed payload, a DB error) is recorded on
    # its own row and skipped: it must not leave the rest of the batch stuck in `processing`.
    candidates: dict[int, frozenset[str]] = {}
    broken: list[tuple[Claimed, str]] = []
    with sessions() as session:
        ids = [r.id for r in eligible]
        events = {e.id: e for e in session.scalars(select(OutboxEvent).where(EVENTS.c.id.in_(ids)))}
        for row in eligible:
            event = events[row.id]
            try:
                candidates[row.id] = consumers[row.id].candidates(session, event.payload, watchers_resolved)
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

    known = [row for row in eligible if row.id in candidates]
    if not known:
        return stats

    # Permissions lookup (for events with candidates) and elders lookup (for care share events), each in
    # its own try/except outside any DB transaction so one failing lookup doesn't delay the other kind.
    perms: dict[str, Perms] = {}
    perm_rows = [row for row in known if candidates[row.id]]
    if perm_rows:
        try:
            perms = permissions_for(church_id, set().union(*(candidates[row.id] for row in perm_rows)))
        except AuthServerUnavailable as exc:
            _record_transient_for(sessions, perm_rows, f"permissions: {exc.args[0]}", stats)
            perm_ids = {r.id for r in perm_rows}
            known = [row for row in known if row.id not in perm_ids]

    elders: list[str] = []
    care_all: list[str] = []
    share_rows = [row for row in known if event_types[row.id] == care_sharing.CARE_LOG_SHARED]
    if share_rows:
        try:
            elders = users_with_permissions(church_id, care_sharing.ELDER_PERMISSION)
            care_all = users_with_permissions(church_id, care_sharing.CARE_ALL_PERMISSION)
        except AuthServerUnavailable as exc:
            _record_transient_for(sessions, share_rows, f"elders: {exc.args[0]}", stats)
            share_ids = {r.id for r in share_rows}
            known = [row for row in known if row.id not in share_ids]

    for index, row in enumerate(known):
        if stop is not None and stop.is_set():
            with sessions() as session:
                stats.released += sum(release(session, EVENTS, r) for r in known[index:])
                session.commit()
            break
        # Exactly this event's candidates: nobody else's permissions can reach its rules.
        event_perms = {u: perms[u] for u in candidates[row.id] if u in perms}
        ctx = _EventContext(
            perms=event_perms,
            possible_watchers=watchers_resolved,
            elder_user_ids=elders,
            care_all_user_ids=care_all,
        )
        _process_one(sessions, row, ctx, stats)
    return stats


def _process_one(
    sessions: sessionmaker[Session],
    row: Claimed,
    ctx: _EventContext,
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
            consumer = _consumer(event)
            if consumer is None:  # checked before the lookup; the row's type can't change since
                raise ValueError("unknown event type")
            stats.deliveries += consumer.process(session, event, ctx)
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
