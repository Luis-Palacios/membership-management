from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Identity, String, func
from sqlalchemy.orm import Mapped, mapped_column

from membership_management.data.care.models.care_case import care_enum
from membership_management.data.care.models.care_log_entry import CareLogSourceKind
from membership_management.data.database import MemberManagementBase
from membership_management.data.small_groups.models.report_conversation import ReportSection


class CareCaseLink(MemberManagementBase):
    """What a care was started from or linked to (rules 34-36): an attendance row, a report section or a
    conversation thread, the same source columns as a care log entry's. After the report or thread is
    deleted the kind stays and the ids go null (`unlinked` event). A care log entry is not a link: moving
    it in sets its own `care_case_id`."""

    __tablename__ = "care_case_links"
    __table_args__ = (
        CheckConstraint("source_section IN ('prayer', 'praise', 'followUp')", name="source_section_valid"),
        CheckConstraint(
            "(source_kind = 'attendance' AND source_section IS NULL AND source_conversation_id IS NULL"
            " AND num_nonnulls(source_member_id, source_guest_id) = 1)"
            " OR (source_kind = 'section' AND source_section IS NOT NULL AND source_member_id IS NULL"
            " AND source_guest_id IS NULL AND source_conversation_id IS NULL)"
            " OR (source_kind = 'conversation' AND source_report_id IS NULL AND source_member_id IS NULL"
            " AND source_guest_id IS NULL AND source_section IS NULL)",
            name="source_matches_kind",
        ),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    care_case_id: Mapped[int] = mapped_column(ForeignKey("care_cases.id", ondelete="CASCADE"), index=True)
    source_kind: Mapped[CareLogSourceKind] = mapped_column(care_enum(CareLogSourceKind, "source_kind", 16))
    source_report_id: Mapped[int | None] = mapped_column(
        ForeignKey("small_group_reports.id", ondelete="SET NULL"), index=True
    )
    source_member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"))
    source_guest_id: Mapped[int | None] = mapped_column(ForeignKey("guests.id"))
    source_section: Mapped[ReportSection | None] = mapped_column(String(16))
    source_conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("report_conversations.id", ondelete="SET NULL"), index=True
    )
    created_by_user_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
