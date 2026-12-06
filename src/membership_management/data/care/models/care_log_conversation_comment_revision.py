from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Identity, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.care.models.care_log_conversation_comment import (
        CareLogConversationComment,
    )


class CareLogConversationCommentRevision(MemberManagementBase):
    """The text a comment had before an edit. Kept for accountability, never returned by the API."""

    __tablename__ = "care_log_conversation_comment_revisions"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    comment_id: Mapped[int] = mapped_column(
        ForeignKey("care_log_conversation_comments.id", ondelete="CASCADE"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    replaced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    comment: Mapped["CareLogConversationComment"] = relationship(back_populates="revisions")
