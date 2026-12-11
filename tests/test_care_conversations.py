"""Care log conversations (care-sharing spec, Part 2): the thread on a done entry, through the routes."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, TypeVar
from unittest.mock import patch
from urllib.parse import quote

from care_db_support import CareDbTestCase
from fastapi.testclient import TestClient
from sqlalchemy import select

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.care.case_services import CareConflictError, add_entry_link
from membership_management.data.care.conversation_consumer import (
    candidate_user_ids,
    process_comment_added,
)
from membership_management.data.care.conversation_notifications import COMMENT_ADDED
from membership_management.data.care.models import (
    CareLogConversation,
    CareLogConversationComment,
    CareLogConversationCommentRevision,
    CareLogConversationRead,
    CareLogEntryShare,
    CareLogEntryShareRecipient,
    CareLogStatus,
)
from membership_management.data.notifications.models import NotificationDelivery, UserNotification
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.small_groups.models import (
    ReportConversation,
    ReportConversationComment,
    ReportStatus,
    SmallGroup,
    SmallGroupReport,
    SmallGroupReportAttendance,
)
from membership_management.notifications.config import notification_settings

if TYPE_CHECKING:
    from membership_management.data.members.models import Member

WRITE = {"careLog": ["view", "create"]}
ELDER = {"careLog": ["view", "create", "all"], "smallGroups": ["view", "all"]}
READ_ONLY = {"careLog": ["view"]}


_T = TypeVar("_T")


def present(value: _T | None) -> _T:
    """A row the test just wrote, as non-null for the type checker."""
    if value is None:
        raise AssertionError("expected a row")
    return value


def _claims(member: Member, perms: dict[str, list[str]] | None = None) -> AuthClaims:
    return AuthClaims(
        sub=member.user_id or "", church="petra-managua", perms=WRITE if perms is None else perms
    )


class _ConversationDbBase(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        rate_limit_module._storage.reset()  # the comment routes are limited per user and minute
        self.alice = self.member("Alice Author", "user-alice")
        self.bob = self.member("Bob Participant", "user-bob")
        self.carol = self.member("Carol Person", "user-carol")
        self.erin = self.member("Erin Elder", "user-erin")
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

    def comment(self, entry_id: int | None = None, body: str = "Hello") -> dict:
        r = self.client.post(
            f"/care-log/{entry_id or self.entry_done.id}/conversation/comments", json={"body": body}
        )
        self.assertEqual(201, r.status_code, r.text)
        return r.json()


class TestCareConversationThread(_ConversationDbBase):
    def test_no_thread_until_a_comment_and_the_entry_says_so(self) -> None:
        r = self.client.get(f"/care-log/{self.entry_done.id}/conversation")
        self.assertEqual((404, "no_conversation"), (r.status_code, r.json()["code"]))
        entry = self.client.get(f"/care-log/{self.entry_done.id}").json()
        self.assertIsNone(entry["conversation"])
        self.assertTrue(entry["canComment"])

    def test_comment_creates_the_thread_and_reads_back(self) -> None:
        thread = self.comment(body="  First  ")
        self.assertEqual({"type": "careLog", "careLogEntryId": self.entry_done.id}, thread["anchor"])
        self.assertIsNone(thread["person"])
        self.assertEqual("open", thread["status"])
        self.assertEqual(["First"], [c["body"] for c in thread["comments"]])
        self.assertEqual("leaders", thread["comments"][0]["author"]["side"])
        self.assertTrue(thread["comments"][0]["mine"])
        got = self.client.get(f"/care-log/{self.entry_done.id}/conversation")
        self.assertEqual(200, got.status_code)
        self.assertEqual(thread["id"], got.json()["id"])
        entry = self.client.get(f"/care-log/{self.entry_done.id}").json()
        self.assertEqual(
            {
                "id": thread["id"],
                "status": "open",
                "commentCount": 1,
                "unread": False,
                "needsMyReply": False,
            },
            entry["conversation"],
        )

    def test_the_other_side_has_unread_and_needs_a_reply(self) -> None:
        self.comment()
        self.as_(self.erin, ELDER)
        entry = self.client.get(f"/care-log/{self.entry_done.id}").json()
        self.assertTrue(entry["conversation"]["unread"])
        self.assertTrue(entry["conversation"]["needsMyReply"])
        thread = self.client.get(f"/care-log/{self.entry_done.id}/conversation").json()
        self.assertEqual(thread["comments"][0]["id"], thread["firstUnreadCommentId"])
        self.assertEqual(204, self.client.post(f"/care-log-conversations/{thread['id']}/read").status_code)
        entry = self.client.get(f"/care-log/{self.entry_done.id}").json()
        self.assertFalse(entry["conversation"]["unread"])
        self.assertTrue(entry["conversation"]["needsMyReply"])

    def test_elder_comment_is_on_the_elders_side_and_a_comment_reopens(self) -> None:
        first = self.comment()
        self.assertEqual(
            200,
            self.client.post(
                f"/care-log-conversations/{first['id']}/resolve",
                json={"lastCommentId": first["comments"][-1]["id"]},
            ).status_code,
        )
        self.as_(self.erin, ELDER)
        # Erin is an elder who sees every entry; her comment reopens the resolved thread.
        thread = self.comment()
        self.assertEqual("open", thread["status"])
        self.assertEqual("elders", thread["comments"][-1]["author"]["side"])
        self.assertIsNone(thread["resolvedAt"])

    def test_errors(self) -> None:
        planned = self.entry(self.alice, [self.carol], status=CareLogStatus.PLANNED)
        r = self.client.post(f"/care-log/{planned.id}/conversation/comments", json={"body": "x"})
        self.assertEqual((422, "not_done"), (r.status_code, r.json()["code"]))

        care = self.care(self.alice, [self.carol])
        inside = self.care_entry(care, self.alice, about=[self.carol])
        r = self.client.post(f"/care-log/{inside.id}/conversation/comments", json={"body": "x"})
        self.assertEqual((409, "inside_care"), (r.status_code, r.json()["code"]))

        # Outside the audience: Carol is the person it is about.
        self.as_(self.carol)
        r = self.client.post(f"/care-log/{self.entry_done.id}/conversation/comments", json={"body": "x"})
        self.assertEqual(404, r.status_code)
        self.assertEqual(404, self.client.get(f"/care-log/{self.entry_done.id}/conversation").status_code)

        # Not linked to a member.
        self.claims = AuthClaims(sub="user-nobody", church="petra-managua", perms=ELDER)
        r = self.client.post(f"/care-log/{self.entry_done.id}/conversation/comments", json={"body": "x"})
        self.assertEqual((409, "link_member"), (r.status_code, r.json()["code"]))

        # Reading only: no `careLog: create`.
        self.as_(self.bob, READ_ONLY)
        r = self.client.post(f"/care-log/{self.entry_done.id}/conversation/comments", json={"body": "x"})
        self.assertEqual(403, r.status_code)

        # Body rules.
        self.as_(self.alice)
        for body in ("", "   ", "x" * 4001):
            r = self.client.post(f"/care-log/{self.entry_done.id}/conversation/comments", json={"body": body})
            self.assertEqual(422, r.status_code)

    def test_edit_and_delete_own_comment_only(self) -> None:
        thread = self.comment(body="Original")
        comment_id = thread["comments"][0]["id"]
        self.as_(self.bob)
        self.assertEqual(
            403,
            self.client.patch(
                f"/care-log-conversation-comments/{comment_id}", json={"body": "x"}
            ).status_code,
        )
        self.assertEqual(403, self.client.delete(f"/care-log-conversation-comments/{comment_id}").status_code)
        self.as_(self.alice)
        edited = self.client.patch(f"/care-log-conversation-comments/{comment_id}", json={"body": "Edited"})
        self.assertEqual("Edited", edited.json()["comments"][0]["body"])
        self.assertIsNotNone(edited.json()["comments"][0]["editedAt"])
        revisions = self.db.scalars(select(CareLogConversationCommentRevision)).all()
        self.assertEqual(["Original"], [r.body for r in revisions])
        deleted = self.client.delete(f"/care-log-conversation-comments/{comment_id}").json()
        self.assertTrue(deleted["comments"][0]["deleted"])
        self.assertIsNone(deleted["comments"][0]["body"])
        again = self.client.patch(f"/care-log-conversation-comments/{comment_id}", json={"body": "Back"})
        self.assertEqual(409, again.status_code)
        # Idempotent delete.
        self.assertEqual(200, self.client.delete(f"/care-log-conversation-comments/{comment_id}").status_code)

    def test_resolve_stale_and_reopen(self) -> None:
        thread = self.comment()
        stale = self.client.post(
            f"/care-log-conversations/{thread['id']}/resolve", json={"lastCommentId": None}
        )
        self.assertEqual(409, stale.status_code)
        self.assertEqual(thread["id"], stale.json()["conversation"]["id"])
        last = thread["comments"][-1]["id"]
        self.as_(self.bob)
        resolved = self.client.post(
            f"/care-log-conversations/{thread['id']}/resolve", json={"lastCommentId": last}
        ).json()
        self.assertEqual("resolved", resolved["status"])
        self.assertEqual(self.bob.id, resolved["resolvedBy"]["memberId"])
        self.assertEqual(
            "open", self.client.post(f"/care-log-conversations/{thread['id']}/reopen").json()["status"]
        )

    def test_deleted_entry_hides_the_thread(self) -> None:
        thread = self.comment()
        comment_id = thread["comments"][0]["id"]
        self.entry_done.deleted_at = self.db.scalar(select(CareLogConversation.created_at))
        self.db.flush()
        self.assertEqual(404, self.client.get(f"/care-log/{self.entry_done.id}/conversation").status_code)
        self.assertEqual(404, self.client.post(f"/care-log-conversations/{thread['id']}/read").status_code)
        self.assertEqual(
            404,
            self.client.patch(
                f"/care-log-conversation-comments/{comment_id}", json={"body": "x"}
            ).status_code,
        )

    def test_notifications_off_writes_no_event_and_on_writes_one(self) -> None:
        with patch.object(notification_settings, "care_log_conversation_notifications_enabled", False):
            self.comment()
        self.assertEqual(0, len(self.db.scalars(select(OutboxEvent)).all()))
        with (
            patch.object(notification_settings, "care_log_conversation_notifications_enabled", True),
            patch("membership_management.api.routers.care_log_conversations.run_fast_path") as fast,
        ):
            self.comment(body="Second")
        events = self.db.scalars(select(OutboxEvent)).all()
        self.assertEqual(["care_log_conversation.comment_added"], [e.event_type for e in events])
        self.assertFalse(events[0].payload["startsThread"])
        fast.assert_called_once()

    def test_reads_are_per_person(self) -> None:
        thread = self.comment()
        reads = self.db.scalars(select(CareLogConversationRead)).all()
        self.assertEqual(["user-alice"], [r.user_id for r in reads])
        self.assertEqual(thread["id"], reads[0].conversation_id)


class TestCareConversationMovesAndShares(_ConversationDbBase):
    def test_an_entry_with_a_thread_cannot_move_into_a_care(self) -> None:
        self.comment()
        care = self.care(self.alice, [self.carol])
        viewer = self.viewer(self.alice, sees_all=True, care_all=True)
        with self.assertRaises(CareConflictError) as caught:
            add_entry_link(
                self.db, viewer, care.id, self.entry_done.id, user_id="user-alice", member_id=self.alice.id
            )
        self.assertEqual("has_conversation", caught.exception.code)

    def test_an_entry_without_a_thread_still_moves(self) -> None:
        care = self.care(self.alice, [self.carol])
        viewer = self.viewer(self.alice, sees_all=True, care_all=True)
        add_entry_link(
            self.db, viewer, care.id, self.entry_done.id, user_id="user-alice", member_id=self.alice.id
        )
        self.db.refresh(self.entry_done)
        self.assertEqual(care.id, self.entry_done.care_case_id)

    def test_share_with_a_message_starts_the_thread(self) -> None:
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            r = self.client.post(f"/care-log/{self.entry_done.id}/share", json={"message": "  Please pray  "})
        self.assertEqual(201, r.status_code, r.text)
        comments = self.db.scalars(select(CareLogConversationComment)).all()
        self.assertEqual(["Please pray"], [c.body for c in comments])
        self.assertEqual("leaders", comments[0].side)
        self.assertEqual("user-alice", comments[0].author_user_id)

    def test_elder_sharing_with_a_message_writes_on_the_elders_side(self) -> None:
        entry = self.entry(self.erin, [self.carol])
        self.as_(self.erin, ELDER)
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            r = self.client.post(f"/care-log/{entry.id}/share", json={"message": "FYI"})
        self.assertEqual(201, r.status_code, r.text)
        self.assertEqual(["elders"], [c.side for c in self.db.scalars(select(CareLogConversationComment))])

    def test_share_without_or_with_a_blank_message_starts_no_thread(self) -> None:
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            self.assertEqual(201, self.client.post(f"/care-log/{self.entry_done.id}/share").status_code)
            other = self.entry(self.alice, [self.carol])
            r = self.client.post(f"/care-log/{other.id}/share", json={"message": "   "})
            self.assertEqual(201, r.status_code)
            too_long = self.entry(self.alice, [self.carol])
            r = self.client.post(f"/care-log/{too_long.id}/share", json={"message": "x" * 4001})
            self.assertEqual(422, r.status_code)
        self.assertEqual(0, len(self.db.scalars(select(CareLogConversation)).all()))

    def test_share_message_on_an_entry_in_a_care_is_refused(self) -> None:
        care = self.care(self.alice, [self.carol])
        inside = self.care_entry(care, self.alice, about=[self.carol])
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            r = self.client.post(f"/care-log/{inside.id}/share", json={"message": "FYI"})
        self.assertEqual((409, "inside_care"), (r.status_code, r.json()["code"]))


LEADER = {
    "careLog": ["view", "create"],
    "smallGroups": ["view"],
    "smallGroupReports": ["view", "create", "submit"],
}
DONE_ENTRY = {
    "kind": "call",
    "status": "done",
    "occurredOn": "2026-11-15",
    "text": "Good call",
    "shareWithElders": True,
}


class TestShareMessageOnTheCheckboxPaths(_ConversationDbBase):
    """Care-sharing rule 22 on create, complete and queued entries: `shareMessage` is the thread's first
    comment, written as `POST /share` writes it."""

    def setUp(self) -> None:
        super().setUp()
        self.group("North", [self.carol], leader=self.alice)
        self.as_(self.alice, LEADER)
        for p in (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch.object(notification_settings, "care_log_conversation_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
            patch("membership_management.api.routers.small_group_reports.run_fast_path"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def create(self, **extra: object) -> dict:
        body = {**DONE_ENTRY, "people": [{"memberId": self.carol.id}], **extra}
        r = self.client.post("/care-log", json=body)
        self.assertEqual(201, r.status_code, r.text)
        return r.json()

    def comments(self) -> list[CareLogConversationComment]:
        return list(
            self.db.scalars(select(CareLogConversationComment).order_by(CareLogConversationComment.id))
        )

    def test_create_with_a_message_shares_and_starts_the_thread(self) -> None:
        created = self.create(shareMessage="  Please pray  ")
        self.assertIsNotNone(created["share"])
        (comment,) = self.comments()
        self.assertEqual(
            ("Please pray", "leaders", "user-alice"), (comment.body, comment.side, comment.author_user_id)
        )
        self.assertEqual(created["id"], comment.conversation.care_log_entry_id)
        self.assertEqual(1, created["conversation"]["commentCount"])
        (event,) = self.db.scalars(select(OutboxEvent).where(OutboxEvent.event_type == COMMENT_ADDED)).all()
        self.assertTrue(event.payload["fromShare"])

    def test_create_without_a_message_or_with_a_blank_one_starts_no_thread(self) -> None:
        self.create()
        self.create(shareMessage="   ")
        self.assertEqual([], self.comments())

    def test_a_message_needs_the_share_and_has_a_limit(self) -> None:
        body = {**DONE_ENTRY, "people": [{"memberId": self.carol.id}], "shareMessage": "Hi"}
        r = self.client.post("/care-log", json={**body, "shareWithElders": False})
        self.assertEqual((422, "share_message"), (r.status_code, r.json()["code"]))
        r = self.client.post("/care-log", json={**body, "shareMessage": "x" * 4001})
        self.assertEqual(422, r.status_code)
        self.assertEqual([], self.comments())
        self.assertEqual([], list(self.db.scalars(select(CareLogEntryShare))))

    def test_an_elder_writes_the_first_comment_on_the_elders_side(self) -> None:
        self.as_(self.erin, ELDER)
        self.create(shareMessage="FYI")
        self.assertEqual(["elders"], [c.side for c in self.comments()])

    def test_a_message_on_an_entry_inside_a_care_is_refused(self) -> None:
        care = self.care(self.alice, [self.carol])
        self.as_(self.erin, {**ELDER, "care": ["view", "update", "all"]})
        r = self.client.post(
            "/care-log",
            json={**DONE_ENTRY, "careCaseId": care.id, "shareMessage": "FYI", "people": []},
        )
        self.assertEqual((409, "inside_care"), (r.status_code, r.json()["code"]))
        self.assertEqual([], list(self.db.scalars(select(CareLogEntryShare))))

    def test_complete_with_a_message_shares_and_starts_the_thread(self) -> None:
        planned = self.entry(self.alice, [self.carol], status=CareLogStatus.PLANNED)
        r = self.client.post(
            f"/care-log/{planned.id}/complete",
            json={
                "text": "Went well",
                "occurredOn": "2026-11-15",
                "shareWithElders": True,
                "shareMessage": " Pray ",
            },
        )
        self.assertEqual(200, r.status_code, r.text)
        self.assertIsNotNone(r.json()["share"])
        (comment,) = self.comments()
        self.assertEqual(("Pray", planned.id), (comment.body, comment.conversation.care_log_entry_id))
        r = self.client.post(
            f"/care-log/{self.entry(self.alice, [self.carol], status=CareLogStatus.PLANNED).id}/complete",
            json={"text": "Went well", "occurredOn": "2026-11-15", "shareMessage": "Hi"},
        )
        self.assertEqual((422, "share_message"), (r.status_code, r.json()["code"]))

    def report(self) -> SmallGroupReport:
        group = self.db.scalar(select(SmallGroup).where(SmallGroup.name == "North"))
        report = SmallGroupReport(
            small_group_id=present(group).id,
            meeting_date=date(2026, 11, 10),
            held=True,
            status=ReportStatus.DRAFT,
            started_by_member_id=self.alice.id,
        )
        self.db.add(report)
        self.db.flush()
        for member in (self.alice, self.carol):
            self.db.add(
                SmallGroupReportAttendance(
                    report_id=report.id, member_id=member.id, attended_group=True, attended_church=True
                )
            )
        self.db.flush()
        return report

    def test_a_queued_entry_sends_its_message_when_the_report_is_submitted(self) -> None:
        report = self.report()
        url = f"/small-group-reports/{report.id}/care-drafts"
        queued = {
            "row": {"memberId": self.carol.id},
            "kind": "call",
            "status": "done",
            "occurredOn": "2026-11-10",
            "people": [{"memberId": self.carol.id}],
            "text": "Followed up",
        }
        r = self.client.post(url, json={**queued, "shareMessage": "Hi"})
        self.assertEqual((422, "share_message"), (r.status_code, r.json()["code"]))
        r = self.client.post(url, json={**queued, "shareWithElders": True, "shareMessage": "  Draft words "})
        self.assertEqual(201, r.status_code, r.text)
        self.assertEqual("Draft words", r.json()["shareMessage"])
        draft_id = r.json()["id"]
        fields = {k: v for k, v in queued.items() if k != "row"}
        r = self.client.patch(
            f"{url}/{draft_id}", json={**fields, "shareWithElders": True, "shareMessage": "Final words"}
        )
        self.assertEqual("Final words", r.json()["shareMessage"])
        r = self.client.patch(f"{url}/{draft_id}", json={**fields, "shareMessage": "Hi"})
        self.assertEqual((422, "share_message"), (r.status_code, r.json()["code"]))
        self.assertEqual([], self.comments())  # nothing is written before the submit
        r = self.client.post(f"/small-group-reports/{report.id}/submit", json={"version": report.version})
        self.assertEqual(200, r.status_code, r.text)
        self.assertEqual(1, r.json()["careEntriesCreated"])
        (comment,) = self.comments()
        self.assertEqual(
            ("Final words", "leaders", "user-alice"), (comment.body, comment.side, comment.author_user_id)
        )
        self.assertIsNotNone(self.db.scalar(select(CareLogEntryShare)))
        (event,) = self.db.scalars(select(OutboxEvent).where(OutboxEvent.event_type == COMMENT_ADDED)).all()
        self.assertTrue(event.payload["fromShare"])

    def test_a_queued_entry_without_a_message_starts_no_thread(self) -> None:
        report = self.report()
        r = self.client.post(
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
        self.assertEqual((201, None), (r.status_code, r.json()["shareMessage"]))
        r = self.client.post(f"/small-group-reports/{report.id}/submit", json={"version": report.version})
        self.assertEqual(200, r.status_code, r.text)
        self.assertEqual([], self.comments())
        self.assertIsNotNone(self.db.scalar(select(CareLogEntryShare)))


REPORT_READER = {"smallGroups": ["view", "all"], "smallGroupReports": ["view", "viewObservations"]}


class TestCareThreadsInTheInbox(_ConversationDbBase):
    def setUp(self) -> None:
        super().setUp()
        self.group_north = self.group("North", [self.carol], leader=self.alice)
        self.group_south = self.group("South", [self.bob])
        self.thread = self.comment()  # Alice (leaders' side) on the entry about Carol

    def inbox(self, query: str = "") -> dict:
        r = self.client.get(f"/report-conversations{query}")
        self.assertEqual(200, r.status_code, r.text)
        return r.json()

    def report_thread(self, last_comment_at: datetime, meeting_date: date) -> ReportConversation:
        report = SmallGroupReport(
            small_group_id=self.group_north.id,
            meeting_date=meeting_date,
            started_by_member_id=self.alice.id,
            submitted_by_member_id=self.alice.id,
            submitted_at=datetime.now(UTC),
            attendances=[
                SmallGroupReportAttendance(member_id=self.carol.id, attended_group=True, attended_church=True)
            ],
        )
        self.db.add(report)
        self.db.flush()
        thread = ReportConversation(
            report_id=report.id,
            member_id=self.carol.id,
            created_by_user_id="user-alice",
            created_at=last_comment_at,
            last_comment_at=last_comment_at,
            last_comment_side="leaders",
            last_comment_user_id="user-alice",
            last_activity_at=last_comment_at,
        )
        self.db.add(thread)
        self.db.flush()
        self.db.add(
            ReportConversationComment(
                conversation_id=thread.id,
                author_user_id="user-alice",
                author_member_id=self.alice.id,
                side="leaders",
                body="About the meeting",
                created_at=last_comment_at,
            )
        )
        self.db.flush()
        return thread

    def test_a_care_row_has_the_entry_and_no_group_or_report(self) -> None:
        self.as_(self.erin, ELDER)
        body = self.inbox()
        self.assertEqual(1, len(body["items"]))
        item = body["items"][0]
        self.assertEqual(self.thread["id"], item["id"])
        self.assertIsNone(item["group"])
        self.assertIsNone(item["report"])
        self.assertIsNone(item["person"])
        self.assertEqual({"type": "careLog", "careLogEntryId": self.entry_done.id}, item["anchor"])
        self.assertEqual(
            {
                "id": self.entry_done.id,
                "kind": "call",
                "occurredOn": "2026-11-20",
                "people": [
                    {"memberId": self.carol.id, "guestId": None, "name": "Carol Person", "viewable": False}
                ],
            },
            item["careLogEntry"],
        )
        self.assertEqual("Hello", item["lastComment"]["excerpt"])
        self.assertTrue(item["needsMyReply"])
        self.assertTrue(item["unread"])
        self.assertEqual({"reply": 1, "open": 1, "resolved": 0, "unread": 1}, body["counts"])
        self.assertEqual(1, body["total"])

    def test_tabs_and_counts_follow_the_callers_side_and_reads(self) -> None:
        self.as_(self.erin, ELDER)
        for tab, expected in (("reply", 1), ("unread", 1), ("open", 1), ("resolved", 0)):
            self.assertEqual(expected, self.inbox(f"?tab={tab}")["total"], tab)
        self.as_(self.alice)  # wrote it: her side, read
        self.assertEqual({"reply": 0, "open": 1, "resolved": 0, "unread": 0}, self.inbox()["counts"])
        self.assertEqual(1, self.inbox("?tab=open")["total"])
        self.assertEqual(0, self.inbox("?tab=reply")["total"])

    def test_the_badge_counts_care_threads(self) -> None:
        self.as_(self.erin, ELDER)
        r = self.client.get("/report-conversations/counts")
        self.assertEqual({"needsMyReply": 1, "hasUnread": True}, r.json())
        self.as_(self.alice)
        r = self.client.get("/report-conversations/counts")
        self.assertEqual({"needsMyReply": 0, "hasUnread": False}, r.json())

    def test_the_group_filter_keeps_entries_about_someone_in_the_group(self) -> None:
        self.as_(self.erin, ELDER)
        self.assertEqual(1, self.inbox(f"?smallGroupId={self.group_north.id}")["total"])
        self.assertEqual(0, self.inbox(f"?smallGroupId={self.group_south.id}")["total"])
        # The counts ignore the filter.
        self.assertEqual(1, self.inbox(f"?smallGroupId={self.group_south.id}")["counts"]["open"])

    def test_a_group_the_caller_does_not_reach_lists_no_care_threads(self) -> None:
        # Dan leads a group Carol is also in, so he sees the entry about her; North isn't his (rule 52).
        dan = self.member("Dan Leader", "user-dan")
        mine = self.group("Dan's group", [self.carol], leader=dan)
        self.as_(dan, {"careLog": ["view"], "smallGroups": ["view"]})
        self.assertEqual(1, self.inbox(f"?tab=open&smallGroupId={mine.id}")["total"])
        outside = self.inbox(f"?tab=open&smallGroupId={self.group_north.id}")
        self.assertEqual((0, []), (outside["total"], outside["items"]))
        self.assertEqual(1, outside["counts"]["open"])  # the counts ignore the filter
        self.assertEqual(
            {"marked": 0},
            self.client.post(f"/report-conversations/read-all?smallGroupId={self.group_north.id}").json(),
        )
        self.assertEqual(
            {"marked": 1}, self.client.post(f"/report-conversations/read-all?smallGroupId={mine.id}").json()
        )

    def test_without_care_log_view_there_are_no_care_threads(self) -> None:
        self.as_(self.erin, REPORT_READER)
        body = self.inbox()
        self.assertEqual((0, 0), (body["total"], body["counts"]["open"]))
        self.assertEqual(
            {"needsMyReply": 0, "hasUnread": False},
            self.client.get("/report-conversations/counts").json(),
        )
        self.as_(self.erin, {"members": ["view"]})
        self.assertEqual(403, self.client.get("/report-conversations").status_code)

    def test_only_the_entrys_audience_sees_the_thread(self) -> None:
        self.as_(self.carol)  # the person it is about
        self.assertEqual(0, self.inbox()["total"])
        self.assertEqual(
            {"needsMyReply": 0, "hasUnread": False}, self.client.get("/report-conversations/counts").json()
        )

    def test_a_deleted_entry_leaves_the_inbox_and_the_badge(self) -> None:
        self.entry_done.deleted_at = datetime.now(UTC)
        self.db.flush()
        self.as_(self.erin, ELDER)
        self.assertEqual(0, self.inbox()["total"])
        self.assertEqual(
            {"needsMyReply": 0, "hasUnread": False}, self.client.get("/report-conversations/counts").json()
        )

    def test_mark_all_read_includes_care_threads(self) -> None:
        self.as_(self.erin, ELDER)
        r = self.client.post("/report-conversations/read-all")
        self.assertEqual({"marked": 1}, r.json())
        self.assertFalse(self.inbox()["items"][0]["unread"])
        self.assertEqual(0, self.inbox()["counts"]["unread"])
        self.assertEqual({"marked": 0}, self.client.post("/report-conversations/read-all").json())
        reads = self.db.scalars(
            select(CareLogConversationRead).where(CareLogConversationRead.user_id == "user-erin")
        ).all()
        self.assertEqual(1, len(reads))

    def test_care_and_report_threads_are_merged_newest_first_and_paged(self) -> None:
        older = self.report_thread(datetime.now(UTC) - timedelta(days=2), date(2026, 11, 1))
        newer = self.report_thread(datetime.now(UTC) + timedelta(minutes=5), date(2026, 11, 8))
        self.as_(self.erin, {**ELDER, **REPORT_READER})
        body = self.inbox("?tab=open")
        self.assertEqual(3, body["total"])
        self.assertEqual(
            [("report", newer.id), ("care", self.thread["id"]), ("report", older.id)],
            [("care" if i["careLogEntry"] else "report", i["id"]) for i in body["items"]],
        )
        self.assertEqual(3, body["counts"]["open"])
        page = self.inbox("?tab=open&limit=1&offset=1")
        self.assertEqual([self.thread["id"]], [i["id"] for i in page["items"]])
        self.assertEqual(3, page["total"])
        # A group filter that holds only the report threads' group: both kinds are about people in North.
        self.assertEqual(3, self.inbox(f"?tab=open&smallGroupId={self.group_north.id}")["total"])
        self.assertEqual(0, self.inbox(f"?tab=open&smallGroupId={self.group_south.id}")["total"])

    def test_resolved_tab_and_period(self) -> None:
        self.client.post(
            f"/care-log-conversations/{self.thread['id']}/resolve",
            json={"lastCommentId": self.thread["comments"][-1]["id"]},
        )
        self.as_(self.erin, ELDER)
        self.assertEqual(1, self.inbox("?tab=resolved")["total"])
        self.assertEqual(0, self.inbox("?tab=open")["total"])
        future = quote((datetime.now(UTC) + timedelta(days=1)).isoformat())
        self.assertEqual(0, self.inbox(f"?tab=resolved&resolvedSince={future}")["total"])
        past = quote((datetime.now(UTC) - timedelta(days=1)).isoformat())
        self.assertEqual(1, self.inbox(f"?tab=resolved&resolvedSince={past}")["total"])


class TestCareConversationNotifications(_ConversationDbBase):
    def setUp(self) -> None:
        super().setUp()
        self.dan = self.member("Dan Leader", "user-dan")
        # Erin is an elder the entry was shared with (a recipient of the share).
        share = CareLogEntryShare(
            care_log_entry_id=self.entry_done.id,
            shared_by_user_id="user-alice",
            shared_by_member_id=self.alice.id,
        )
        self.db.add(share)
        self.db.flush()
        self.db.add(
            CareLogEntryShareRecipient(share_id=share.id, user_id="user-erin", member_id=self.erin.id)
        )
        self.db.flush()
        self.perms = {
            "user-alice": WRITE,
            "user-bob": WRITE,
            "user-carol": WRITE,
            "user-dan": WRITE,
            "user-erin": ELDER,
        }
        self.patches = [
            patch.object(notification_settings, "care_log_conversation_notifications_enabled", True),
            patch.object(notification_settings, "in_app_notifications_enabled", True),
            patch.object(notification_settings, "push_notifications_enabled", False),
            patch("membership_management.api.routers.care_log_conversations.run_fast_path"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def events(self) -> list[OutboxEvent]:
        return list(
            self.db.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type == COMMENT_ADDED).order_by(OutboxEvent.id)
            )
        )

    def run_event(self, event: OutboxEvent) -> int:
        candidates = candidate_user_ids(self.db, event.payload, ())
        perms = {u: self.perms[u] for u in candidates if u in self.perms}
        return process_comment_added(self.db, event, perms)

    def recipients(self) -> dict[str, UserNotification]:
        return {n.user_id: n for n in self.db.scalars(select(UserNotification))}

    def test_the_first_comment_goes_to_the_entry_people_and_the_share_recipients(self) -> None:
        self.comment(body="Please pray")
        (event,) = self.events()
        self.assertTrue(event.payload["startsThread"])
        self.assertEqual(frozenset({"user-bob", "user-erin"}), candidate_user_ids(self.db, event.payload, ()))
        self.assertEqual(2, self.run_event(event))  # one email each
        notified = self.recipients()
        self.assertEqual({"user-bob", "user-erin"}, set(notified))
        bob, erin = notified["user-bob"], notified["user-erin"]
        self.assertEqual(
            {
                "actorName": "Alice Author",
                "kind": "call",
                "occurredOn": "2026-11-20",
                "startedBy": "leaders",
                "reason": "onEntry",
            },
            bob.data,
        )
        self.assertEqual("elder", erin.data["reason"])
        self.assertEqual("care-log-conversation.new", bob.template)
        self.assertEqual("care_log_conversation", bob.category)
        self.assertEqual(f"/care-log/{self.entry_done.id}", bob.path)
        thread = present(self.db.scalar(select(CareLogConversation)))
        self.assertEqual(f"care_log_conversation:{thread.id}", bob.subject_key)
        self.assertNotIn("Please pray", str(bob.data))
        deliveries = self.db.scalars(select(NotificationDelivery)).all()
        self.assertEqual({("email", "care_log_conversation")}, {(d.channel, d.category) for d in deliveries})

    def test_a_shares_message_skips_the_share_recipients_but_later_comments_do_not(self) -> None:
        other = self.entry(self.alice, [self.carol], participants=[self.bob])
        with (
            patch.object(notification_settings, "care_log_share_notifications_enabled", True),
            patch("membership_management.api.routers.care_log.run_fast_path"),
        ):
            r = self.client.post(f"/care-log/{other.id}/share", json={"message": "Please pray"})
        self.assertEqual(201, r.status_code, r.text)
        share = present(
            self.db.scalar(select(CareLogEntryShare).where(CareLogEntryShare.care_log_entry_id == other.id))
        )
        self.db.add(
            CareLogEntryShareRecipient(share_id=share.id, user_id="user-erin", member_id=self.erin.id)
        )
        self.db.flush()
        (event,) = self.events()
        self.assertTrue(event.payload["fromShare"])
        # The share's own notification tells erin; this one reaches only the entry's people.
        self.assertEqual(frozenset({"user-bob"}), candidate_user_ids(self.db, event.payload, ()))
        self.assertEqual(1, self.run_event(event))
        self.assertEqual({"user-bob"}, set(self.recipients()))
        # A later leaders'-side comment on the same thread does reach her (rule 25).
        self.comment(other.id, "More news")
        later = self.events()[1]
        self.assertNotIn("fromShare", later.payload)
        self.assertEqual(frozenset({"user-bob", "user-erin"}), candidate_user_ids(self.db, later.payload, ()))

    def test_one_notification_per_thread_until_the_person_opens_it(self) -> None:
        self.comment(body="One")
        self.run_event(self.events()[0])
        self.comment(body="Two")
        second = self.events()[1]
        self.assertFalse(second.payload["startsThread"])
        self.assertEqual(0, self.run_event(second))  # bob and erin are still holding the first
        thread = present(self.db.scalar(select(CareLogConversation)))
        self.as_(self.bob)
        self.client.post(f"/care-log-conversations/{thread.id}/read")
        # Opening the thread marks its in-app entries read (notifications rule 13).
        self.assertIsNotNone(self.recipients()["user-bob"].read_at)
        self.assertIsNone(self.recipients()["user-erin"].read_at)
        self.as_(self.alice)
        self.comment(body="Three")
        self.assertEqual(1, self.run_event(self.events()[2]))  # bob again; erin still holds the first
        newest = present(
            self.db.scalars(select(UserNotification).order_by(UserNotification.id.desc())).first()
        )
        self.assertEqual(("user-bob", "care-log-conversation.reply"), (newest.user_id, newest.template))

    def test_elders_side_comments_skip_the_share_recipients_and_never_the_commenter(self) -> None:
        self.comment(body="Leaders first")
        self.run_event(self.events()[0])
        self.as_(self.erin, ELDER)
        self.comment(body="Elders answer")
        answer = self.events()[1]
        self.assertEqual("elders", answer.payload["side"])
        self.assertEqual(
            frozenset({"user-alice", "user-bob"}), candidate_user_ids(self.db, answer.payload, ())
        )
        self.run_event(answer)
        alice = present(
            self.db.scalar(select(UserNotification).where(UserNotification.user_id == "user-alice"))
        )
        self.assertEqual(("onEntry", "leaders"), (alice.data["reason"], alice.data["startedBy"]))
        self.assertEqual("care-log-conversation.reply", alice.template)
        erin_entries = self.db.scalars(
            select(UserNotification).where(UserNotification.user_id == "user-erin")
        ).all()
        self.assertEqual(1, len(erin_entries))  # only the leaders'-side one; never the elders' own

    def test_a_commenter_who_is_not_on_the_entry_hears_back_as_commented(self) -> None:
        # Dan sees the entry through a group he leads that holds Carol.
        self.group("North", [self.carol], leader=self.dan)
        leader = {**WRITE, "smallGroups": ["view"]}
        self.perms["user-dan"] = leader
        self.as_(self.dan, leader)
        self.comment(body="From a leader")
        self.run_event(self.events()[0])
        self.as_(self.alice)
        self.comment(body="Thanks")
        reply = self.events()[1]
        self.assertIn("user-dan", candidate_user_ids(self.db, reply.payload, ()))
        self.run_event(reply)
        dan = present(self.db.scalar(select(UserNotification).where(UserNotification.user_id == "user-dan")))
        self.assertEqual("commented", dan.data["reason"])

    def test_only_those_who_can_still_read_the_entry_are_told(self) -> None:
        self.comment()
        event = self.events()[0]
        # Bob lost `careLog: view`, Erin is missing from the snapshot: nobody is told.
        self.assertEqual(0, process_comment_added(self.db, event, {"user-bob": {"careLog": ["create"]}}))
        # An entry about Bob, with Bob and Carol named: the person never sees it, so Bob isn't told.
        about = self.entry(self.alice, [self.bob], participants=[self.bob, self.carol])
        self.comment(about.id)
        second = self.events()[1]
        self.assertEqual(
            frozenset({"user-bob", "user-carol"}), candidate_user_ids(self.db, second.payload, ())
        )
        self.assertEqual(1, process_comment_added(self.db, second, self.perms))
        self.assertEqual(["user-carol"], [n.user_id for n in self.db.scalars(select(UserNotification))])

    def test_a_deleted_entry_gives_nothing(self) -> None:
        self.comment()
        event = self.events()[0]
        self.entry_done.deleted_at = datetime.now(UTC)
        self.db.flush()
        self.assertEqual(frozenset(), candidate_user_ids(self.db, event.payload, ()))
        self.assertEqual(0, self.run_event(event))

    def test_no_event_when_the_flag_is_off(self) -> None:
        with patch.object(notification_settings, "care_log_conversation_notifications_enabled", False):
            self.comment()
        self.assertEqual([], self.events())


class TestCareConversationPreferences(_ConversationDbBase):
    def test_the_switch_exists_for_everyone_with_care_log_view(self) -> None:
        with (
            patch.object(notification_settings, "care_log_conversation_notifications_enabled", True),
            patch.object(notification_settings, "push_notifications_enabled", True),
        ):
            prefs = self.client.get("/me/notification-preferences").json()
            self.assertTrue(prefs["email"]["careLogConversation"])
            self.assertTrue(prefs["push"]["careLogConversation"])
            self.assertTrue(prefs["available"]["careLogConversation"])
            self.assertTrue(prefs["availablePush"]["careLogConversation"])
            # Not an elder-only switch (unlike the share's): a plain `careLog: view` caller has it too.
            self.as_(self.bob, READ_ONLY)
            prefs = self.client.get("/me/notification-preferences").json()
            self.assertTrue(prefs["available"]["careLogConversation"])
            # Without `careLog: view` there is nothing to be told about.
            self.as_(self.bob, {"smallGroupReports": ["view"]})
            prefs = self.client.get("/me/notification-preferences").json()
            self.assertFalse(prefs["available"]["careLogConversation"])
            self.assertFalse(prefs["availablePush"]["careLogConversation"])

    def test_the_flags_gate_availability(self) -> None:
        with (
            patch.object(notification_settings, "care_log_conversation_notifications_enabled", False),
            patch.object(notification_settings, "push_notifications_enabled", True),
        ):
            prefs = self.client.get("/me/notification-preferences").json()
            self.assertFalse(prefs["available"]["careLogConversation"])
            self.assertFalse(prefs["availablePush"]["careLogConversation"])

    def test_the_switch_can_be_changed(self) -> None:
        updated = self.client.put(
            "/me/notification-preferences",
            json={"email": {"careLogConversation": False}, "push": {"careLogConversation": False}},
        ).json()
        self.assertFalse(updated["email"]["careLogConversation"])
        self.assertFalse(updated["push"]["careLogConversation"])
        self.assertTrue(updated["email"]["careLogShare"])  # the others keep their value
        bad = self.client.put("/me/notification-preferences", json={"email": {"careLogConversation": None}})
        self.assertEqual(422, bad.status_code)
