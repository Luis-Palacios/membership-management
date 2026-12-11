"""What auth-server is told about the church (multi-tenancy spec, contracts): the lookups carry it, and
every delivery's payload names it."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from care_db_support import CareDbTestCase
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from membership_management.data.notifications.models import NotificationDelivery
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.tenancy import use_church
from membership_management.notifications import auth_server
from membership_management.notifications.deliveries import NotificationRequest, create_deliveries
from membership_management.notifications.sender import SendOutcome
from membership_management.notifications.sending import send_due_deliveries


class AuthServerCallsTest(unittest.TestCase):
    def client(self, seen: list[httpx.Request]) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path.endswith("with-permission"):
                return httpx.Response(200, json={"userIds": ["u1"]})
            return httpx.Response(200, json={"users": {}})

        return httpx.Client(base_url="http://auth", transport=httpx.MockTransport(handler))

    def test_with_permission_sends_the_church_in_the_query(self) -> None:
        seen: list[httpx.Request] = []
        with patch.object(auth_server, "_http", return_value=self.client(seen)):
            auth_server.users_with_permissions("petra-sur", ["care:view", "care:all"])
        query = seen[0].url.params.multi_items()
        self.assertEqual(
            [("church", "petra-sur"), ("permission", "care:view"), ("permission", "care:all")], query
        )

    def test_permissions_send_the_church_in_the_body(self) -> None:
        seen: list[httpx.Request] = []
        with patch.object(auth_server, "_http", return_value=self.client(seen)):
            auth_server.permissions_for("petra-sur", {"b", "a"})
        self.assertEqual({"churchId": "petra-sur", "userIds": ["a", "b"]}, json.loads(seen[0].content))


class DeliveryPayloadTest(CareDbTestCase):
    def test_every_delivery_payload_carries_its_church(self) -> None:
        sur = self.other_church()
        with use_church(sur):
            event = OutboxEvent(
                event_type="x",
                schema_version=1,
                aggregate_type="x",
                aggregate_id=1,
                payload={},
                created_at=datetime.now(UTC),
                next_attempt_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
            self.db.add(event)
            self.db.flush()
            request = NotificationRequest(
                recipient_user_id="u1",
                category="report_conversation",
                channel="email",
                template="t",
                payload={"to": "a"},
                not_after=datetime.now(UTC) + timedelta(days=1),
            )
            self.assertEqual(1, create_deliveries(self.db, event.id, [request]))
            payload = self.db.scalars(select(NotificationDelivery.payload)).one()
        self.assertEqual({"to": "a", "churchId": "petra-sur"}, payload)


class PendingDeliveryChurchTest(CareDbTestCase):
    def test_a_delivery_queued_without_churchid_is_sent_with_it(self) -> None:
        sur = self.other_church()
        sent: list[dict] = []

        class Recorder:
            def send(self, payload, idempotency_key):  # noqa: ANN001, ANN202
                sent.append(dict(payload))
                return SendOutcome("sent")

        with use_church(sur):
            event = OutboxEvent(
                event_type="x",
                schema_version=1,
                aggregate_type="x",
                aggregate_id=1,
                payload={},
                created_at=datetime.now(UTC),
                next_attempt_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
            self.db.add(event)
            self.db.flush()
            # As stored before this deploy: the payload has no churchId.
            self.db.add(
                NotificationDelivery(
                    source_event_id=event.id,
                    recipient_user_id="u1",
                    category="report_conversation",
                    channel="email",
                    template="t",
                    payload={"to": "a"},
                    next_attempt_at=datetime.now(UTC) - timedelta(hours=1),
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                )
            )
            self.db.flush()
        sessions = sessionmaker(bind=self.connection, join_transaction_mode="create_savepoint")
        send_due_deliveries(sessions, Recorder(), sur)
        self.assertEqual([{"to": "a", "churchId": "petra-sur"}], sent)
