from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Identity, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_log_entry import CareLogEntry
    from membership_management.data.members.models import Member


class CareLogEntryParticipant(MemberManagementBase):
    """Staff who took part in an entry ("with whom", care spec rule 3). Being named gives them the entry
    (`care_log_visible_condition`) and so completing or cancelling a plan; not editing it. Members only."""

    __tablename__ = "care_log_entry_participants"
    __table_args__ = (UniqueConstraint("entry_id", "member_id"),)

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("care_log_entries.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)

    entry: Mapped["CareLogEntry"] = relationship(back_populates="participants")
    # Every composite foreign key shares `church_id`: relationships writing it together say so.
    member: Mapped["Member"] = relationship(overlaps="entry,participants")
