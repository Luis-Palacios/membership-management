from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Identity, Index, String, desc
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase
from membership_management.data.small_groups.models.report_conversation import (
    ConversationSide,
    ConversationStatus,
)

if TYPE_CHECKING:
    from membership_management.data.care.models.care_log_conversation_comment import (
        CareLogConversationComment,
    )
    from membership_management.data.care.models.care_log_entry import CareLogEntry
    from membership_management.data.members.models import Member


class CareLogConversation(MemberManagementBase):
    """The discussion of one done care log entry (care-sharing spec, Part 2, rules 16-21): at most one
    per entry. Same status and `last_*` columns as `report_conversations`; its own tables because that
    one requires a report and checks access through it. The user ids are JWT `sub`s (no foreign key).
    """

    __tablename__ = "care_log_conversations"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'resolved')", name="status_valid"),
        CheckConstraint("last_comment_side IN ('elders', 'leaders')", name="last_comment_side_valid"),
        CheckConstraint(
            "(status = 'open' AND resolved_by_user_id IS NULL AND resolved_by_member_id IS NULL"
            " AND resolved_at IS NULL)"
            " OR (status = 'resolved' AND resolved_by_user_id IS NOT NULL"
            " AND resolved_by_member_id IS NOT NULL AND resolved_at IS NOT NULL)",
            name="resolved_columns_match_status",
        ),
        Index("ix_care_log_conversations_last_comment_at_desc", desc("last_comment_at")),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    # The cascade is the database's (entries are soft-deleted in practice, so the thread is hidden by
    # the entry's `deleted_at`, never by this).
    care_log_entry_id: Mapped[int] = mapped_column(
        ForeignKey("care_log_entries.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[ConversationStatus] = mapped_column(String(16), default="open")
    created_by_user_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_by_user_id: Mapped[str | None] = mapped_column(String)
    resolved_by_member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_comment_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_comment_side: Mapped[ConversationSide] = mapped_column(String(8))
    last_comment_user_id: Mapped[str] = mapped_column(String)
    # The newest comment's `created_at` counting deleted ones (conversations rule 17).
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    entry: Mapped["CareLogEntry"] = relationship()
    resolved_by: Mapped["Member | None"] = relationship(foreign_keys=[resolved_by_member_id])
    comments: Mapped[list["CareLogConversationComment"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan", passive_deletes=True
    )
