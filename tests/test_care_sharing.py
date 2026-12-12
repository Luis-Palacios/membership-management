"""Care sharing with the elders (care-sharing spec, Part 1): unit and DB integration tests."""

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from sqlalchemy import select

from membership_management.api.care_log import share_schema
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.care.models import (
    CareLogEntryShare,
    CareLogEntryShareRecipient,
    CareLogKind,
    CareLogStatus,
)
from membership_management.data.care.share_notifications import (
    CARE_LOG_SHARED,
    CATEGORY,
    TEMPLATE,
    process_care_log_shared,
)
from membership_management.data.members.models import Member
from membership_management.data.notifications.models import (
    NotificationDelivery,
    UserNotification,
)
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.small_groups.models import (
    ReportStatus,
    SmallGroupReport,
    SmallGroupReportAttendance,
)
from membership_management.notifications.config import NotificationSettings, notification_settings

WRITE = {"careLog": ["view", "create"]}
LEADER_PERMS = {
    "careLog": ["view", "create"],
    "smallGroups": ["view"],
    "smallGroupReports": ["view", "create", "submit"],
}
ELDER_PERMS = {"careLog": ["view", "create", "all"]}


def _claims(member: Member, perms: dict[str, list[str]] | None = None) -> AuthClaims:
    return AuthClaims(
        sub=member.user_id or "", church="petra-managua", perms=WRITE if perms is None else perms
    )


class TestCareSharingConfigAndSchema(unittest.TestCase):
    """Pure unit tests that run without a database."""

    def test_flag_requires_internal_api_token_and_enables_worker(self) -> None:
        with self.assertRaises(ValueError):
            NotificationSettings(
                ENVIRONMENT="local",
                auth_server_url="http://localhost:5000",
                care_log_share_notifications_enabled=True,
                internal_api_token=None,
            )
        s = NotificationSettings(
            ENVIRONMENT="local",
            auth_server_url="http://localhost:5000",
            care_log_share_notifications_enabled=True,
            push_notifications_enabled=False,
            internal_api_token="secret",  # noqa: S106
        )
        self.assertTrue(s.any_emails_enabled)
        self.assertTrue(s.worker_enabled)
        self.assertFalse(s.push_enabled_for(s.care_log_share_notifications_enabled))

    def test_share_schema_visibility_and_ordering(self) -> None:
        t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=5)
        t2 = t0 + timedelta(minutes=10)
        share = CareLogEntryShare(
            shared_by_user_id="user-sharer",
            shared_by_member_id=1,
            shared_by=Member(id=1, name="Alice"),
            created_at=t0,
            recipients_resolved_at=t0,
            recipients=[
                CareLogEntryShareRecipient(
                    user_id="u-zoe", member_id=4, seen_at=None, member=Member(id=4, name="Zoe")
                ),
                CareLogEntryShareRecipient(
                    user_id="u-bob", member_id=2, seen_at=t2, member=Member(id=2, name="Bob")
                ),
                CareLogEntryShareRecipient(
                    user_id="u-amy", member_id=3, seen_at=None, member=Member(id=3, name="Amy")
                ),
                CareLogEntryShareRecipient(
                    user_id="u-dan", member_id=5, seen_at=t1, member=Member(id=5, name="Dan")
                ),
            ],
        )
        # Sharer sees recipients: seen first by seenAt asc (Dan, Bob), then unseen by name (Amy, Zoe)
        for_sharer = share_schema(share, caller_user_id="user-sharer")
        self.assertFalse(for_sharer.recipients_pending)
        if for_sharer.recipients is None:
            self.fail("expected recipients")
        self.assertEqual(["Dan", "Bob", "Amy", "Zoe"], [r.name for r in for_sharer.recipients])

        # Recipient sees recipients too
        for_recipient = share_schema(share, caller_user_id="u-amy")
        self.assertIsNotNone(for_recipient.recipients)

        # Everyone else sees recipients=None
        for_other = share_schema(share, caller_user_id="u-other")
        self.assertIsNone(for_other.recipients)

        # Past 24h deadline: recipientsPending is False even when recipients_resolved_at is None
        expired = CareLogEntryShare(
            shared_by_user_id="user-sharer",
            shared_by_member_id=1,
            shared_by=Member(id=1, name="Alice"),
            created_at=datetime.now(UTC) - timedelta(hours=25),
            recipients_resolved_at=None,
            recipients=[],
        )
        self.assertFalse(share_schema(expired, caller_user_id="user-sharer").recipients_pending)


class _ShareDbBase(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.member("Alice Author", "user-alice")
        self.bob = self.member("Bob Participant", "user-bob")
        self.carol = self.member("Carol Person", "user-carol")
        self.erin = self.member("Erin Elder", "user-erin")
        self.frank = self.member("Frank Elder", "user-frank")
        self.entry_done = self.entry(self.alice, [self.carol], participants=[self.bob])
        self.claims = _claims(self.alice)
        app.dependency_overrides[get_members_db] = lambda: self.db
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        super().tearDown()

    def as_(self, member: Member, perms: dict[str, list[str]] | None = None) -> None:
        self.claims = _claims(member, perms)


class TestCareSharingRoutes(_ShareDbBase):
    def test_share_disabled_returns_404_sharing_disabled(self) -> None:
        with patch.object(notification_settings, "care_log_share_notifications_enabled", False):
            r = self.client.post(f"/care-log/{self.entry_done.id}/share")
            self.assertEqual((404, "sharing_disabled"), (r.status_code, r.json()["code"]))

            r_create = self.client.post(
                "/care-log",
                json={
                    "kind": "call",
                    "status": "done",
                    "occurredOn": "2026-11-15",
                    "people": [{"memberId": self.carol.id}],
                    "text": "Called",
                    "shareWithElders": True,
                },
            )
            self.assertEqual((404, "sharing_disabled"), (r_create.status_code, r_create.json()["code"]))

    def test_share_route_success_and_errors(self) -> None:
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path") as mock_fp,
        ):
            # Not on entry (elder not author/participant) -> 403 not_on_entry
            self.as_(self.erin, ELDER_PERMS)
            r = self.client.post(f"/care-log/{self.entry_done.id}/share")
            self.assertEqual((403, "not_on_entry"), (r.status_code, r.json()["code"]))

            # Outside audience -> 404
            self.as_(self.carol)
            self.assertEqual(404, self.client.post(f"/care-log/{self.entry_done.id}/share").status_code)

            # Unlinked -> 409 link_member
            self.claims = AuthClaims(sub="user-unlinked", church="petra-managua", perms=ELDER_PERMS)
            r = self.client.post(f"/care-log/{self.entry_done.id}/share")
            self.assertEqual((409, "link_member"), (r.status_code, r.json()["code"]))

            # Planned entry -> 422 not_done
            self.as_(self.alice)
            planned = self.entry(self.alice, [self.carol], status=CareLogStatus.PLANNED)
            r = self.client.post(f"/care-log/{planned.id}/share")
            self.assertEqual((422, "not_done"), (r.status_code, r.json()["code"]))

            # Participant can share -> 201 + outbox event + fast path
            self.as_(self.bob)
            r = self.client.post(f"/care-log/{self.entry_done.id}/share")
            self.assertEqual(201, r.status_code)
            body = r.json()
            self.assertEqual({"memberId": self.bob.id, "name": "Bob Participant"}, body["sharedBy"])
            self.assertTrue(body["recipientsPending"])
            self.assertEqual([], body["recipients"])
            mock_fp.assert_called_once()

            event = self.db.scalar(select(OutboxEvent).where(OutboxEvent.event_type == CARE_LOG_SHARED))
            if event is None:
                self.fail("expected outbox event")
            self.assertEqual(event.created_at, event.next_attempt_at)
            self.assertEqual(event.created_at + timedelta(hours=24), event.expires_at)

            # Second share -> 409 already_shared
            self.as_(self.alice)
            r2 = self.client.post(f"/care-log/{self.entry_done.id}/share")
            self.assertEqual((409, "already_shared"), (r2.status_code, r2.json()["code"]))

    def test_create_and_complete_with_share_with_elders(self) -> None:
        self.group("North", [self.carol], leader=self.alice)
        self.as_(self.alice, LEADER_PERMS)
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path") as mock_fp,
        ):
            # Planned + shareWithElders -> 422 not_done
            r = self.client.post(
                "/care-log",
                json={
                    "kind": "call",
                    "status": "planned",
                    "occurredOn": "2099-01-01",
                    "people": [{"memberId": self.carol.id}],
                    "shareWithElders": True,
                },
            )
            self.assertEqual((422, "not_done"), (r.status_code, r.json()["code"]))

            # Done + shareWithElders -> 201 and shared
            r = self.client.post(
                "/care-log",
                json={
                    "kind": "call",
                    "status": "done",
                    "occurredOn": "2026-11-15",
                    "people": [{"memberId": self.carol.id}],
                    "text": "Good call",
                    "shareWithElders": True,
                },
            )
            self.assertEqual(201, r.status_code)
            created = r.json()
            self.assertIsNotNone(created["share"])
            self.assertFalse(created["canShare"])

            # Complete planned with shareWithElders -> 200 and shared
            planned = self.entry(self.alice, [self.carol], status=CareLogStatus.PLANNED)
            r_comp = self.client.post(
                f"/care-log/{planned.id}/complete",
                json={"text": "Went well", "occurredOn": "2026-11-15", "shareWithElders": True},
            )
            self.assertEqual(200, r_comp.status_code)
            self.assertIsNotNone(r_comp.json()["share"])
            self.assertEqual(2, mock_fp.call_count)

    def test_seen_and_entry_schema_visibility(self) -> None:
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            # Share entry_done
            self.assertEqual(201, self.client.post(f"/care-log/{self.entry_done.id}/share").status_code)
            share = self.db.scalar(
                select(CareLogEntryShare).where(CareLogEntryShare.care_log_entry_id == self.entry_done.id)
            )
            if share is None:
                self.fail("expected share")
            self.db.add(
                CareLogEntryShareRecipient(share_id=share.id, user_id="user-erin", member_id=self.erin.id)
            )
            self.db.add(
                CareLogEntryShareRecipient(share_id=share.id, user_id="user-frank", member_id=self.frank.id)
            )
            share.recipients_resolved_at = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
            event = self.db.scalar(select(OutboxEvent).where(OutboxEvent.event_type == CARE_LOG_SHARED))
            if event is None:
                self.fail("expected outbox event")
            self.db.add(
                UserNotification(
                    user_id="user-erin",
                    source_event_id=event.id,
                    category=CATEGORY,
                    template=TEMPLATE,
                    data={},
                    path=f"/care-log/{self.entry_done.id}",
                    subject_key=f"care_log_share:{self.entry_done.id}",
                )
            )
            self.db.flush()

            # Participant Bob (neither sharer nor recipient) sees share.recipients = None
            self.as_(self.bob)
            body_bob = self.client.get(f"/care-log/{self.entry_done.id}").json()
            self.assertIsNotNone(body_bob["share"])
            self.assertIsNone(body_bob["share"]["recipients"])
            # Calling seen as non-recipient is a silent 204 no-op
            self.assertEqual(204, self.client.post(f"/care-log/{self.entry_done.id}/seen").status_code)

            # Elder Erin marks seen -> sets seen_at and marks notification read
            self.as_(self.erin, ELDER_PERMS)
            self.assertEqual(204, self.client.post(f"/care-log/{self.entry_done.id}/seen").status_code)
            body_erin = self.client.get(f"/care-log/{self.entry_done.id}").json()
            names = [r["name"] for r in body_erin["share"]["recipients"]]
            self.assertEqual(["Erin Elder", "Frank Elder"], names)
            self.assertIsNotNone(body_erin["share"]["recipients"][0]["seenAt"])
            self.assertIsNone(body_erin["share"]["recipients"][1]["seenAt"])
            notif = self.db.scalar(select(UserNotification).where(UserNotification.user_id == "user-erin"))
            if notif is None:
                self.fail("expected notification")
            self.assertIsNotNone(notif.read_at)

    def test_me_features_and_notification_preferences(self) -> None:
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch.object(notification_settings, "push_notifications_enabled", True),
        ):
            me = self.client.get("/me").json()
            self.assertTrue(me["features"]["careLogSharing"])

            # Non-elder sees available.careLogShare = False
            prefs_non_elder = self.client.get("/me/notification-preferences").json()
            self.assertFalse(prefs_non_elder["available"]["careLogShare"])
            self.assertFalse(prefs_non_elder["availablePush"]["careLogShare"])
            self.assertTrue(prefs_non_elder["email"]["careLogShare"])

            # Elder sees available.careLogShare = True
            self.as_(self.erin, ELDER_PERMS)
            prefs_elder = self.client.get("/me/notification-preferences").json()
            self.assertTrue(prefs_elder["available"]["careLogShare"])
            self.assertTrue(prefs_elder["availablePush"]["careLogShare"])

            # Toggle off
            updated = self.client.put(
                "/me/notification-preferences",
                json={"email": {"careLogShare": False}, "push": {"careLogShare": False}},
            ).json()
            self.assertFalse(updated["email"]["careLogShare"])
            self.assertFalse(updated["push"]["careLogShare"])

    def test_report_care_draft_share_with_elders_and_submit(self) -> None:
        group = self.group("North", [self.carol], leader=self.alice)
        self.as_(self.alice, LEADER_PERMS)
        report = SmallGroupReport(
            small_group_id=group.id,
            meeting_date=date(2026, 11, 10),
            held=True,
            status=ReportStatus.DRAFT,
            started_by_member_id=self.alice.id,
        )
        self.db.add(report)
        self.db.flush()
        self.db.add(
            SmallGroupReportAttendance(
                report_id=report.id, member_id=self.alice.id, attended_group=True, attended_church=True
            )
        )
        self.db.add(
            SmallGroupReportAttendance(
                report_id=report.id, member_id=self.carol.id, attended_group=True, attended_church=True
            )
        )
        self.db.flush()

        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.small_group_reports.run_fast_path") as mock_fp,
        ):
            # Planned draft with shareWithElders -> 422 not_done
            r_bad = self.client.post(
                f"/small-group-reports/{report.id}/care-drafts",
                json={
                    "row": {"memberId": self.carol.id},
                    "kind": "call",
                    "status": "planned",
                    "occurredOn": "2099-01-01",
                    "people": [{"memberId": self.carol.id}],
                    "shareWithElders": True,
                },
            )
            self.assertEqual((422, "not_done"), (r_bad.status_code, r_bad.json()["code"]))

            # Done draft with shareWithElders -> 201
            r_ok = self.client.post(
                f"/small-group-reports/{report.id}/care-drafts",
                json={
                    "row": {"memberId": self.carol.id},
                    "kind": "call",
                    "status": "done",
                    "occurredOn": "2026-11-10",
                    "people": [{"memberId": self.carol.id}],
                    "text": "Followed up",
                    "shareWithElders": True,
                },
            )
            self.assertEqual(201, r_ok.status_code)
            self.assertTrue(r_ok.json()["shareWithElders"])

            # Submit report with flag turned off -> 422 sharing_disabled
            with patch.object(notification_settings, "care_log_share_notifications_enabled", False):
                r_off = self.client.post(
                    f"/small-group-reports/{report.id}/submit",
                    json={"version": report.version},
                )
                self.assertEqual((422, "sharing_disabled"), (r_off.status_code, r_off.json()["code"]))

            # Submit report -> creates entry + share + outbox event
            r_sub = self.client.post(
                f"/small-group-reports/{report.id}/submit",
                json={"version": report.version},
            )
            self.assertEqual(200, r_sub.status_code)
            self.assertEqual(1, r_sub.json()["careEntriesCreated"])
            shares = self.db.scalars(select(CareLogEntryShare)).all()
            self.assertEqual(1, len(shares))
            self.assertEqual(self.alice.id, shares[0].shared_by_member_id)
            share_event = self.db.scalar(select(OutboxEvent).where(OutboxEvent.event_type == CARE_LOG_SHARED))
            if share_event is None:
                self.fail("expected share outbox event")
            mock_fp.assert_any_call(share_event.id)

    def test_consumer_resolves_recipients_and_creates_notifications(self) -> None:
        unlinked = "user-no-member"
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch.object(notification_settings, "in_app_notifications_enabled", True),
            patch.object(notification_settings, "push_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            self.assertEqual(201, self.client.post(f"/care-log/{self.entry_done.id}/share").status_code)
            event = self.db.scalar(select(OutboxEvent).where(OutboxEvent.event_type == CARE_LOG_SHARED))
            if event is None:
                self.fail("expected outbox event")

            # Elders: alice (sharer -> dropped), carol (about -> dropped), erin (kept), unlinked (dropped)
            deliveries = process_care_log_shared(
                self.db, event, ["user-alice", "user-carol", "user-erin", unlinked]
            )
            self.assertEqual(2, deliveries)  # email + push for erin

            recipients = self.db.scalars(select(CareLogEntryShareRecipient)).all()
            self.assertEqual(["user-erin"], [r.user_id for r in recipients])

            share = self.db.scalar(select(CareLogEntryShare))
            if share is None:
                self.fail("expected share")
            self.assertIsNotNone(share.recipients_resolved_at)

            entries = self.db.scalars(select(UserNotification)).all()
            self.assertEqual(1, len(entries))
            self.assertEqual(f"care_log_share:{self.entry_done.id}", entries[0].subject_key)
            self.assertEqual(
                {
                    "actorName": "Alice Author",
                    "kind": CareLogKind.CALL.value,
                    "occurredOn": self.entry_done.occurred_on.isoformat(),
                    "reason": "elder",
                },
                entries[0].data,
            )

            delivs = self.db.scalars(select(NotificationDelivery)).all()
            self.assertEqual({"email", "push"}, {d.channel for d in delivs})

    def test_consumer_in_care_filters_and_deleted_entry_resolves_timestamp(self) -> None:
        grace = self.member("Grace ElderOwner", "user-grace")
        self.member("Helen ElderNoCare", "user-helen")
        care = self.care(self.alice, [self.frank], owners=[grace], title="Care for Carol")
        in_care_entry = self.entry(self.alice, [self.carol])
        in_care_entry.care_case_id = care.id
        in_care_entry.visibility = None
        self.db.flush()

        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch.object(notification_settings, "in_app_notifications_enabled", False),
            patch.object(notification_settings, "push_notifications_enabled", False),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            self.as_(self.alice, {"careLog": ["view", "create", "all"], "care": ["all"]})
            self.assertEqual(201, self.client.post(f"/care-log/{in_care_entry.id}/share").status_code)
            event = self.db.scalar(select(OutboxEvent).where(OutboxEvent.event_type == CARE_LOG_SHARED))
            if event is None:
                self.fail("expected outbox event")

            # Elders:
            # - frank: in CareCasePerson -> dropped
            # - helen: not care:all and not CareCaseOwner -> dropped
            # - grace: CareCaseOwner -> kept
            # - erin: in care:all -> kept
            deliveries = process_care_log_shared(
                self.db,
                event,
                ["user-frank", "user-helen", "user-grace", "user-erin"],
                care_all_user_ids=["user-erin"],
            )
            self.assertEqual(2, deliveries)
            recipients = {r.user_id for r in self.db.scalars(select(CareLogEntryShareRecipient)).all()}
            self.assertEqual({"user-erin", "user-grace"}, recipients)

        # Deleted entry before consumer runs -> sets recipients_resolved_at and 0 deliveries
        self.as_(self.alice)
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            e2 = self.entry(self.alice, [self.carol])
            self.assertEqual(201, self.client.post(f"/care-log/{e2.id}/share").status_code)
            e2.deleted_at = datetime.now(UTC)
            self.db.flush()
            ev2 = self.db.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.event_type == CARE_LOG_SHARED, OutboxEvent.aggregate_id == e2.id
                )
            )
            if ev2 is None:
                self.fail("expected outbox event")
            self.assertEqual(0, process_care_log_shared(self.db, ev2, ["user-erin"]))
            share2 = self.db.scalar(
                select(CareLogEntryShare).where(CareLogEntryShare.care_log_entry_id == e2.id)
            )
            if share2 is None:
                self.fail("expected share")
            self.assertIsNotNone(share2.recipients_resolved_at)
