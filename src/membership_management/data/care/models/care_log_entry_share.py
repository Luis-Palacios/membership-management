from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Identity, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_log_entry import CareLogEntry
    from membership_management.data.care.models.care_log_entry_share_recipient import (
        CareLogEntryShareRecipient,
    )
    from membership_management.data.members.models import Member


class CareLogEntryShare(MemberManagementBase):
    """One share of a done care log entry with the elders (care-sharing spec, Part 1, rules 1-5).

    At most one share per entry (unique `care_log_entry_id`). `shared_by_user_id` is a JWT `sub` (no
    foreign key); `recipients_resolved_at` is null until the outbox consumer resolves the snapshot of
    recipients and writes `care_log_entry_share_recipients`.
    """

    __tablename__ = "care_log_entry_shares"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    care_log_entry_id: Mapped[int] = mapped_column(
        ForeignKey("care_log_entries.id", ondelete="CASCADE"), unique=True
    )
    shared_by_user_id: Mapped[str] = mapped_column(String)
    shared_by_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    recipients_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    entry: Mapped["CareLogEntry"] = relationship()
    shared_by: Mapped["Member"] = relationship(foreign_keys=[shared_by_member_id])
    recipients: Mapped[list["CareLogEntryShareRecipient"]] = relationship(
        back_populates="share", cascade="all, delete-orphan", passive_deletes=True
    )
