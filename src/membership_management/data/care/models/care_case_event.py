from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, ForeignKey, Identity, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.care.models.care_case import CareEventKind, care_enum
from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.members.models import Member


class CareCaseEvent(MemberManagementBase):
    """One thing the server recorded in a care's stream (rule 29). `data` holds ids and name snapshots,
    written once and never edited."""

    __tablename__ = "care_case_events"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    care_case_id: Mapped[int] = mapped_column(ForeignKey("care_cases.id", ondelete="CASCADE"), index=True)
    kind: Mapped[CareEventKind] = mapped_column(care_enum(CareEventKind, "kind", 16))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    by_user_id: Mapped[str] = mapped_column(String)
    by_member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    by_member: Mapped["Member | None"] = relationship(foreign_keys=[by_member_id])
