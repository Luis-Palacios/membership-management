from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Identity, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_case import CareCase
    from membership_management.data.guests.models import Guest
    from membership_management.data.members.models import Member


class CareCasePerson(MemberManagementBase):
    """A person (member or guest) a care is about; exactly one of `member_id`, `guest_id`."""

    __tablename__ = "care_case_people"
    __table_args__ = (
        UniqueConstraint("care_case_id", "member_id"),
        UniqueConstraint("care_case_id", "guest_id", name="uq_care_case_people_care_case_id_guest_id"),
        CheckConstraint("num_nonnulls(member_id, guest_id) = 1", name="one_person"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    care_case_id: Mapped[int] = mapped_column(ForeignKey("care_cases.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"), index=True)
    guest_id: Mapped[int | None] = mapped_column(ForeignKey("guests.id"), index=True)

    care_case: Mapped["CareCase"] = relationship(back_populates="people")
    # Every composite foreign key shares `church_id`: relationships writing it together say so.
    member: Mapped["Member | None"] = relationship(overlaps="care_case,people")
    guest: Mapped["Guest | None"] = relationship(overlaps="care_case,member,people")
