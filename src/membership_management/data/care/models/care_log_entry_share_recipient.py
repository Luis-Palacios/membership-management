from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_log_entry_share import CareLogEntryShare
    from membership_management.data.members.models import Member


class CareLogEntryShareRecipient(MemberManagementBase):
    """Snapshot of one elder/admin notified about a shared care log entry (care-sharing spec, rules 9-12).

    `user_id` is a JWT `sub` (no foreign key); `seen_at` is set once when the recipient opens the
    entry's page (`POST /care-log/{id}/seen`).
    """

    __tablename__ = "care_log_entry_share_recipients"

    share_id: Mapped[int] = mapped_column(
        ForeignKey("care_log_entry_shares.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    share: Mapped["CareLogEntryShare"] = relationship(back_populates="recipients")
    member: Mapped["Member"] = relationship(foreign_keys=[member_id])
