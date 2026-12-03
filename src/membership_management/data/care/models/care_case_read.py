from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Identity, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from membership_management.data.database import MemberManagementBase


class CareCaseRead(MemberManagementBase):
    """How far a user has read a care (rule 28), like `report_conversation_reads`: the care is unread for
    them while its `last_activity_at` is after `last_read_at` and by someone else. Marking it read sets
    `last_read_at` to the care's `last_activity_at`, never back."""

    __tablename__ = "care_case_reads"
    __table_args__ = (UniqueConstraint("care_case_id", "user_id"),)

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    care_case_id: Mapped[int] = mapped_column(ForeignKey("care_cases.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(String, index=True)
    last_read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
