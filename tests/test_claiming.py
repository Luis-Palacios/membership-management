"""DB integration tests for outbox/delivery lease claiming and fenced updates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from care_db_support import CareDbTestCase

from membership_management.data.claiming import (
    MAX_ATTEMPTS,
    claim,
    fenced_update,
    record_exception,
    record_transient,
    release,
)
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.tenancy import use_church

if TYPE_CHECKING:
    from sqlalchemy import Table

EVENTS = cast("Table", OutboxEvent.__table__)


class ClaimingTests(CareDbTestCase):
    def _event(
        self,
        *,
        status: str = "pending",
        attempts: int = 0,
        failures: int = 0,
        next_attempt_at: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> OutboxEvent:
        now = datetime.now(UTC)
        row = OutboxEvent(
            event_type="test.event",
            schema_version=1,
            aggregate_type="test",
            aggregate_id=1,
            payload={},
            status=status,
            attempts=attempts,
            failures=failures,
            created_at=now,
            next_attempt_at=next_attempt_at or (now - timedelta(seconds=5)),
            expires_at=expires_at or (now + timedelta(hours=1)),
        )
        self.db.add(row)
        self.db.flush()
        return row

    def test_claim_scopes_to_church_handles_expiry_and_poison_cap(self) -> None:
        now = datetime.now(UTC)
        due = self._event()
        future = self._event(next_attempt_at=now + timedelta(minutes=10))
        expired = self._event(expires_at=now - timedelta(seconds=1))
        poisoned = self._event(attempts=MAX_ATTEMPTS)

        sur = self.other_church("petra-sur")
        with use_church(sur):
            other_due = self._event()

        result = claim(self.db, EVENTS, "processing", church_id=self.church.id)

        self.assertEqual([due.id], [c.id for c in result.claimed])
        self.assertEqual(1, result.expired)
        self.assertEqual(1, result.dead)

        self.db.expire_all()
        due_row = self.db.get_one(OutboxEvent, due.id)
        self.assertEqual("processing", due_row.status)
        self.assertEqual(1, due_row.attempts)
        self.assertIsNotNone(due_row.claim_token)
        self.assertEqual(result.claimed[0].claim_token, due_row.claim_token)

        self.assertEqual("pending", self.db.get_one(OutboxEvent, future.id).status)

        expired_row = self.db.get_one(OutboxEvent, expired.id)
        self.assertEqual("expired", expired_row.status)
        self.assertIsNone(expired_row.claim_token)

        poisoned_row = self.db.get_one(OutboxEvent, poisoned.id)
        self.assertEqual("dead", poisoned_row.status)
        self.assertIsNone(poisoned_row.claim_token)
        self.assertEqual("poison cap", poisoned_row.last_error)

        with use_church(sur):
            self.assertEqual("pending", self.db.get_one(OutboxEvent, other_due.id).status)

    def test_fenced_update_rejects_lost_lease_and_outcome_helpers(self) -> None:
        ev1 = self._event()
        ev2 = self._event()
        ev3 = self._event()
        claimed = {c.id: c for c in claim(self.db, EVENTS, "processing", church_id=self.church.id).claimed}
        c1, c2, c3 = claimed[ev1.id], claimed[ev2.id], claimed[ev3.id]

        # First fenced update succeeds and clears claim_token; second call with same lease fails.
        self.assertTrue(fenced_update(self.db, EVENTS, c1, status="processed"))
        self.assertFalse(fenced_update(self.db, EVENTS, c1, status="failed"))
        self.db.expire_all()
        row1 = self.db.get_one(OutboxEvent, ev1.id)
        self.assertEqual("processed", row1.status)
        self.assertIsNone(row1.claim_token)

        # record_transient refunds attempts and advances failures/next_attempt_at.
        before_transient = datetime.now(UTC)
        self.assertTrue(record_transient(self.db, EVENTS, c2, "503 unavailable"))
        self.db.expire_all()
        row2 = self.db.get_one(OutboxEvent, ev2.id)
        self.assertEqual("failed", row2.status)
        self.assertEqual(0, row2.attempts)
        self.assertEqual(1, row2.failures)
        self.assertEqual("503 unavailable", row2.last_error)
        self.assertGreater(row2.next_attempt_at, before_transient + timedelta(seconds=30))

        # record_exception keeps the attempt counted toward poison cap.
        self.assertTrue(record_exception(self.db, EVENTS, c3, "ValueError"))
        self.db.expire_all()
        row3 = self.db.get_one(OutboxEvent, ev3.id)
        self.assertEqual("failed", row3.status)
        self.assertEqual(1, row3.attempts)
        self.assertEqual(1, row3.failures)

        # release returns an untried row to pending and refunds attempts.
        ev4 = self._event()
        c4 = claim(self.db, EVENTS, "processing", church_id=self.church.id).claimed[0]
        self.assertTrue(release(self.db, EVENTS, c4))
        self.db.expire_all()
        row4 = self.db.get_one(OutboxEvent, ev4.id)
        self.assertEqual("pending", row4.status)
        self.assertEqual(0, row4.attempts)
        self.assertIsNone(row4.claim_token)
