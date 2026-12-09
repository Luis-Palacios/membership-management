from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Identity, Index, Text, func
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase
from membership_management.data.prayer.models.prayer_request import PrayerUpdateKind, prayer_enum

if TYPE_CHECKING:
    from membership_management.data.members.models import Member
    from membership_management.data.prayer.models.prayer_request import PrayerRequest


class PrayerRequestUpdate(MemberManagementBase):
    """One row of a request's stream (rules 13 and 14): a note someone wrote, or an event the server
    wrote (never edited). `text` is the note, or the note that came with a status change. `data` holds
    the event's ids, e.g. `{"status": "answered"}` or `{"reportId": 431, "meetingDate": "2026-12-03"}`."""

    __tablename__ = "prayer_request_updates"
    __table_args__ = (
        CheckConstraint("char_length(text) BETWEEN 1 AND 2000", name="text_length"),
        CheckConstraint("kind <> 'note' OR text IS NOT NULL", name="note_has_text"),
        CheckConstraint("kind = 'note' OR edited_at IS NULL", name="only_notes_are_edited"),
        # Rule 16: *Still praying* once per report.
        Index(
            "uq_prayer_request_updates_prayed_report",
            "prayer_request_id",
            sql_text("(data->>'reportId')"),
            unique=True,
            postgresql_where=sql_text("kind = 'prayed'"),
        ),
        Index("ix_prayer_request_updates_prayer_request_id_created_at", "prayer_request_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    prayer_request_id: Mapped[int] = mapped_column(ForeignKey("prayer_requests.id", ondelete="CASCADE"))
    kind: Mapped[PrayerUpdateKind] = mapped_column(prayer_enum(PrayerUpdateKind, "kind", 24))
    text: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=sql_text("'{}'::jsonb"))
    author_member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    prayer_request: Mapped["PrayerRequest"] = relationship(back_populates="updates")
    author: Mapped["Member | None"] = relationship(foreign_keys=[author_member_id])
