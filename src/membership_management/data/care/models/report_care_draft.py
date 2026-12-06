from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    Text,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase

if TYPE_CHECKING:
    from membership_management.data.members.models import Member


class ReportCareDraft(MemberManagementBase):
    """A care log entry queued from an attendance row while its report is still a draft (care spec rules
    65-68). It is not a care log entry: only its writer sees it, and submitting the report creates every
    queued entry in the same transaction (then deletes these rows). Deleting the draft report deletes its
    queue.

    `payload` is the entry's fields as `POST /care-log` takes them (camelCase, without `source`), after
    validation; `author_perms` is the writer's JWT `perms` when they last saved it, which the submit uses to
    judge the entry as the writer would have been judged. `author_user_id` is a JWT `sub` (no foreign key);
    the row is `member_id` or `guest_id` of the report's attendance list.
    """

    __tablename__ = "report_care_drafts"
    __table_args__ = (
        CheckConstraint("num_nonnulls(member_id, guest_id) = 1", name="one_person"),
        Index("ix_report_care_drafts_report_id_author_user_id", "report_id", "author_user_id"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    report_id: Mapped[int] = mapped_column(
        ForeignKey("small_group_reports.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[str] = mapped_column(String)
    author_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"))
    guest_id: Mapped[int | None] = mapped_column(ForeignKey("guests.id"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    author_perms: Mapped[dict[str, list[str]]] = mapped_column(JSONB)
    share_with_elders: Mapped[bool] = mapped_column(Boolean, server_default=false(), default=False)
    # Care-sharing rule 22: the first comment of the shared entry's conversation, written at submit.
    share_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    author: Mapped["Member"] = relationship(foreign_keys=[author_member_id])
