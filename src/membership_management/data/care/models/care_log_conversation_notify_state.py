from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from membership_management.data.database import MemberManagementBase


class CareLogConversationNotifyState(MemberManagementBase):
    """When a user was last notified about a care log conversation (rule 26: one notification per
    thread until they open it). Same semantics as `report_conversation_notify_state`."""

    __tablename__ = "care_log_conversation_notify_state"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)  # auth-server user id, no FK
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("care_log_conversations.id", ondelete="CASCADE"), primary_key=True
    )
    last_notified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
