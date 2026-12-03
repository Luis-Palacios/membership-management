from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, Date, DateTime, Enum, ForeignKey, Identity, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_case_owner import CareCaseOwner
    from membership_management.data.care.models.care_case_person import CareCasePerson
    from membership_management.data.members.models import Member


class CareStatus(StrEnum):
    """Where a care is (care spec rule 22)."""

    OPEN = "open"
    MONITORING = "monitoring"
    CLOSED = "closed"


class CareVisibility(StrEnum):
    """Who can open a care (rule 17). Stored as sent, camelCase like `ReportSection`'s `followUp`."""

    PRIVATE = "private"
    PEOPLES_LEADERS = "peoplesLeaders"
    ALL_LEADERS = "allLeaders"


class CareEventKind(StrEnum):
    """What a stream event says (rule 29): written by the server, never edited."""

    STARTED = "started"
    STATUS = "status"
    URGENT = "urgent"
    OWNERS = "owners"
    VISIBILITY = "visibility"
    PEOPLE = "people"
    PRAYER = "prayer"
    LINKED = "linked"
    UNLINKED = "unlinked"
    REOPENED = "reopened"
    CLOSED = "closed"
    ENTRY_MOVED = "entryMoved"


def care_enum(enum: type[StrEnum], name: str, length: int) -> Enum:
    """VARCHAR + CHECK, like the care log's enums (a new value needs a hand-written migration)."""
    return Enum(
        enum,
        native_enum=False,
        create_constraint=True,
        length=length,
        name=name,
        values_callable=lambda values: [v.value for v in values],
    )


class CareCase(MemberManagementBase):
    """Something going on that needs following up until it is closed (care spec, Part 2). Never deleted:
    closed. `user_id` columns are JWT `sub`s of auth-server users (strings, no foreign key).
    `last_activity_at` is set on every entry and event and never moved back; with
    `last_activity_by_user_id` it drives *Unread*. Earlier values of the text fields are in
    `care_case_revisions`, never returned."""

    __tablename__ = "care_cases"
    __table_args__ = (
        CheckConstraint("char_length(title) BETWEEN 1 AND 120", name="title_length"),
        CheckConstraint("char_length(description) BETWEEN 1 AND 4000", name="description_length"),
        CheckConstraint("char_length(others) <= 200", name="others_length"),
        CheckConstraint("char_length(prayer_summary) BETWEEN 1 AND 280", name="prayer_summary_length"),
        # The check-in is required while open or monitoring and null once closed (rule 23).
        CheckConstraint("(status = 'closed') = (next_check_in_on IS NULL)", name="check_in_iff_not_closed"),
        CheckConstraint(
            "(status = 'closed') = (closed_at IS NOT NULL)"
            " AND (status = 'closed') = (closing_note IS NOT NULL)"
            " AND (status = 'closed') = (closed_by_user_id IS NOT NULL)",
            name="closed_fields",
        ),
        CheckConstraint(
            "num_nonnulls(prayer_summary, prayer_summary_at) IN (0, 2)", name="prayer_summary_together"
        ),
        Index("ix_care_cases_status_next_check_in_on", "status", "next_check_in_on"),
        Index("ix_care_cases_prayer_summary_at", "prayer_summary_at"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text)
    others: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[CareStatus] = mapped_column(care_enum(CareStatus, "status", 16))
    urgent: Mapped[bool] = mapped_column(default=False, server_default="false")
    visibility: Mapped[CareVisibility] = mapped_column(care_enum(CareVisibility, "visibility", 16))
    # A church date; null exactly when closed.
    next_check_in_on: Mapped[date | None] = mapped_column(Date)
    prayer_summary: Mapped[str | None] = mapped_column(String(280))
    prayer_summary_by_member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"))
    prayer_summary_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_by_user_id: Mapped[str] = mapped_column(String)
    started_by_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_activity_by_user_id: Mapped[str] = mapped_column(String)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by_user_id: Mapped[str | None] = mapped_column(String)
    closing_note: Mapped[str | None] = mapped_column(Text)

    started_by: Mapped["Member"] = relationship(foreign_keys=[started_by_member_id])
    prayer_summary_by: Mapped["Member | None"] = relationship(foreign_keys=[prayer_summary_by_member_id])
    people: Mapped[list["CareCasePerson"]] = relationship(
        back_populates="care_case",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="CareCasePerson.id",
    )
    owners: Mapped[list["CareCaseOwner"]] = relationship(
        back_populates="care_case",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="CareCaseOwner.id",
    )
