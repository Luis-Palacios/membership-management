from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    String,
    Text,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.members.models import Member
    from membership_management.data.prayer.models.prayer_request_person import PrayerRequestPerson
    from membership_management.data.prayer.models.prayer_request_update import PrayerRequestUpdate
    from membership_management.data.small_groups.models import SmallGroup, SmallGroupReport


class PrayerStatus(StrEnum):
    """Where a request is (prayer requests rule 12)."""

    PRAYING = "praying"
    ANSWERED = "answered"
    CLOSED = "closed"


class PrayerVisibility(StrEnum):
    """Who can see a request (rule 18). Stored as sent, camelCase like `ReportSection`'s `followUp`."""

    GROUP = "group"
    PRIVATE = "private"
    ALL_LEADERS = "allLeaders"


class PrayerAnswerKind(StrEnum):
    """How God answered (rule 12)."""

    AS_ASKED = "asAsked"
    DIFFERENTLY = "differently"


class PrayerUpdateKind(StrEnum):
    """What a row of a request's stream is (rules 13 and 14): `note` is the only one a person writes."""

    NOTE = "note"
    PRAYED = "prayed"
    CREATED = "created"
    STATUS_CHANGED = "statusChanged"
    VISIBILITY_CHANGED = "visibilityChanged"
    UNLINKED = "unlinked"


def prayer_enum(enum: type[StrEnum], name: str, length: int) -> Enum:
    """VARCHAR + CHECK, like the care enums (a new value needs a hand-written migration)."""
    return Enum(
        enum,
        native_enum=False,
        create_constraint=True,
        length=length,
        name=name,
        values_callable=lambda values: [v.value for v in values],
    )


class PrayerRequest(MemberManagementBase):
    """Something the church prays for, with a status and dated updates (prayer requests spec).

    `text` holds tagged people as tokens like a report item's (`small_groups/report_items.py`);
    `people` indexes them and always matches. `source_report_id` is the report whose prayer item
    created it, null for one added by hand and for one unlinked from its report (rule 9): the report's
    deletion sets it null too. `author_user_id` is a JWT `sub` (no foreign key). `last_activity_at` is
    set on creation, an update, *Still praying* and a status change, and never moved back (rule 15).
    """

    __tablename__ = "prayer_requests"
    __table_args__ = (
        CheckConstraint("char_length(text) BETWEEN 1 AND 1024", name="text_length"),
        CheckConstraint("char_length(others) BETWEEN 1 AND 200", name="others_length"),
        CheckConstraint("char_length(answer) BETWEEN 1 AND 2000", name="answer_length"),
        CheckConstraint("char_length(closed_note) BETWEEN 1 AND 2000", name="closed_note_length"),
        # Rule 18: `group` needs a group.
        CheckConstraint(
            "visibility <> 'group' OR small_group_id IS NOT NULL", name="group_visibility_needs_group"
        ),
        # Rule 12: the answer is there exactly when answered.
        CheckConstraint(
            "(status = 'answered') = (answer_kind IS NOT NULL)"
            " AND (status = 'answered') = (answer IS NOT NULL)"
            " AND (status = 'answered') = (answered_on IS NOT NULL)",
            name="answer_iff_answered",
        ),
        CheckConstraint("status = 'closed' OR closed_note IS NULL", name="closed_note_only_when_closed"),
        CheckConstraint(
            "NOT unlinked_from_report OR source_report_id IS NULL", name="unlinked_has_no_report"
        ),
        Index("ix_prayer_requests_small_group_id_status", "small_group_id", "status"),
        Index("ix_prayer_requests_status_last_activity_at", "status", "last_activity_at"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    # Null is the church (no group).
    small_group_id: Mapped[int | None] = mapped_column(ForeignKey("small_groups.id"), index=True)
    # A church date, never in the future.
    requested_on: Mapped[date] = mapped_column(Date)
    text: Mapped[str] = mapped_column(Text)
    others: Mapped[str | None] = mapped_column(String(200))
    visibility: Mapped[PrayerVisibility] = mapped_column(prayer_enum(PrayerVisibility, "visibility", 16))
    status: Mapped[PrayerStatus] = mapped_column(
        prayer_enum(PrayerStatus, "status", 16), server_default=PrayerStatus.PRAYING.value
    )
    answer_kind: Mapped[PrayerAnswerKind | None] = mapped_column(
        prayer_enum(PrayerAnswerKind, "answer_kind", 16)
    )
    answer: Mapped[str | None] = mapped_column(Text)
    # A church date, not before `requested_on`.
    answered_on: Mapped[date | None] = mapped_column(Date)
    closed_note: Mapped[str | None] = mapped_column(Text)
    # Deleting the report keeps the request (the service decides which to delete first, rule 9).
    source_report_id: Mapped[int | None] = mapped_column(
        ForeignKey("small_group_reports.id", ondelete="SET NULL"), index=True
    )
    unlinked_from_report: Mapped[bool] = mapped_column(Boolean, server_default=sql_text("false"))
    author_user_id: Mapped[str] = mapped_column(String)
    author_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    small_group: Mapped["SmallGroup | None"] = relationship()
    source_report: Mapped["SmallGroupReport | None"] = relationship(overlaps="small_group")
    author: Mapped["Member"] = relationship(foreign_keys=[author_member_id])
    people: Mapped[list["PrayerRequestPerson"]] = relationship(
        back_populates="prayer_request",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="PrayerRequestPerson.id",
    )
    updates: Mapped[list["PrayerRequestUpdate"]] = relationship(
        back_populates="prayer_request", cascade="all, delete-orphan", passive_deletes=True
    )
