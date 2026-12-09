"""Prayer requests, stage 1: the tables refuse what the rules say can't be stored."""

from __future__ import annotations

from datetime import date

from care_db_support import CareDbTestCase
from sqlalchemy.exc import IntegrityError

from membership_management.data.prayer.models import (
    PrayerAnswerKind,
    PrayerRequest,
    PrayerRequestPerson,
    PrayerRequestUpdate,
    PrayerStatus,
    PrayerUpdateKind,
    PrayerVisibility,
)


class PrayerSchemaTest(CareDbTestCase):
    def request(self, **overrides: object) -> PrayerRequest:
        author = self.member("Ana Author", "user-ana")
        fields: dict[str, object] = {
            "requested_on": date(2026, 12, 1),
            "text": "For the surgery",
            "visibility": PrayerVisibility.ALL_LEADERS,
            "author_user_id": "user-ana",
            "author_member_id": author.id,
        }
        fields.update(overrides)
        return PrayerRequest(**fields)

    def refused(self, request: PrayerRequest) -> None:
        self.db.add(request)
        with self.assertRaises(IntegrityError):
            self.db.flush()
        self.db.rollback()

    def test_a_plain_request_is_stored_as_praying(self) -> None:
        request = self.request()
        self.db.add(request)
        self.db.flush()
        self.db.refresh(request)
        self.assertEqual(PrayerStatus.PRAYING, request.status)
        self.assertFalse(request.unlinked_from_report)

    def test_group_visibility_needs_a_group(self) -> None:
        self.refused(self.request(visibility=PrayerVisibility.GROUP))

    def test_answered_needs_kind_answer_and_date_and_nothing_else_has_them(self) -> None:
        self.refused(self.request(status=PrayerStatus.ANSWERED))
        self.refused(self.request(answer="It healed", answered_on=date(2026, 12, 8)))
        self.refused(self.request(answer_kind=PrayerAnswerKind.AS_ASKED))

    def test_a_closed_note_only_belongs_to_a_closed_request(self) -> None:
        self.refused(self.request(closed_note="gone"))

    def test_text_is_not_empty_or_longer_than_1024(self) -> None:
        self.refused(self.request(text=""))
        self.refused(self.request(text="x" * 1025))

    def test_others_has_text_when_set(self) -> None:
        self.refused(self.request(others=""))

    def test_a_person_is_tagged_once_per_request(self) -> None:
        request = self.request()
        pia = self.member("Pia Person")
        request.people = [PrayerRequestPerson(member_id=pia.id), PrayerRequestPerson(member_id=pia.id)]
        self.refused(request)

    def test_a_person_is_a_member_or_a_guest_not_both(self) -> None:
        request = self.request()
        pia = self.member("Pia Person")
        guest = self.guest("Gus Guest")
        request.people = [PrayerRequestPerson(member_id=pia.id, guest_id=guest.id)]
        self.refused(request)

    def test_still_praying_is_unique_per_report(self) -> None:
        request = self.request()
        author_id = request.author_member_id
        data = {"reportId": 431, "meetingDate": "2026-12-03"}
        request.updates = [
            PrayerRequestUpdate(kind=PrayerUpdateKind.PRAYED, data=data, author_member_id=author_id),
            PrayerRequestUpdate(kind=PrayerUpdateKind.PRAYED, data=data, author_member_id=author_id),
        ]
        self.refused(request)

    def test_a_note_has_text_and_only_a_note_is_edited(self) -> None:
        request = self.request()
        request.updates = [PrayerRequestUpdate(kind=PrayerUpdateKind.NOTE)]
        self.refused(request)
