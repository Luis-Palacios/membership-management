from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Identity, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.prayer.models.prayer_request import PrayerRequest


class PrayerRequestPerson(MemberManagementBase):
    """A person (member or guest) tagged in a request: one row per token in its text (as report items)."""

    __tablename__ = "prayer_request_people"
    __table_args__ = (
        # NULLs are distinct in Postgres, so a guest's row never collides with a member's here.
        UniqueConstraint("prayer_request_id", "member_id"),
        UniqueConstraint(
            "prayer_request_id", "guest_id", name="uq_prayer_request_people_prayer_request_id_guest_id"
        ),
        CheckConstraint("num_nonnulls(member_id, guest_id) = 1", name="one_person"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    prayer_request_id: Mapped[int] = mapped_column(
        ForeignKey("prayer_requests.id", ondelete="CASCADE"), index=True
    )
    member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"), index=True)
    guest_id: Mapped[int | None] = mapped_column(ForeignKey("guests.id"), index=True)

    prayer_request: Mapped["PrayerRequest"] = relationship(back_populates="people")
