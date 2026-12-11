from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, Integer, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from membership_management.data.database import MemberManagementBase
from membership_management.data.small_groups.models.small_group import SmallGroup

if TYPE_CHECKING:
    from membership_management.data.guests.models import Guest
    from membership_management.data.members.models import Member


class SmallGroupRosterPosition(MemberManagementBase):
    """Per-group custom display/report order for a member or guest (group-member-order spec)."""

    __tablename__ = "small_group_roster_positions"
    __table_args__ = (
        CheckConstraint("num_nonnulls(member_id, guest_id) = 1", name="one_person"),
        CheckConstraint("position >= 0", name="non_negative_position"),
        Index(
            "uq_small_group_roster_positions_member",
            "small_group_id",
            "member_id",
            unique=True,
            postgresql_where=text("member_id IS NOT NULL"),
        ),
        Index(
            "uq_small_group_roster_positions_guest",
            "small_group_id",
            "guest_id",
            unique=True,
            postgresql_where=text("guest_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    small_group_id: Mapped[int] = mapped_column(ForeignKey("small_groups.id"), index=True)
    member_id: Mapped[int | None] = mapped_column(ForeignKey("members.id"), index=True)
    guest_id: Mapped[int | None] = mapped_column(ForeignKey("guests.id"), index=True)
    position: Mapped[int] = mapped_column(Integer)

    member: Mapped["Member | None"] = relationship()
    guest: Mapped["Guest | None"] = relationship(overlaps="member")
    small_group: Mapped[SmallGroup] = relationship(overlaps="guest,member")
