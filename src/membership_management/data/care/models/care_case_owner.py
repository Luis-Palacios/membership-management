from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Identity, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_case import CareCase
    from membership_management.data.members.models import Member


class CareCaseOwner(MemberManagementBase):
    """Someone responsible for a care (rules 24-26). `user_id` is the member's auth-server user when they
    were added (a JWT `sub`, no foreign key): the access function compares it with the caller's `sub`."""

    __tablename__ = "care_case_owners"
    __table_args__ = (UniqueConstraint("care_case_id", "member_id"),)

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    care_case_id: Mapped[int] = mapped_column(ForeignKey("care_cases.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    user_id: Mapped[str] = mapped_column(String, index=True)
    added_by_user_id: Mapped[str] = mapped_column(String)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    care_case: Mapped["CareCase"] = relationship(back_populates="owners")
    # Every composite foreign key shares `church_id`: relationships writing it together say so.
    member: Mapped["Member"] = relationship(overlaps="care_case,owners")
