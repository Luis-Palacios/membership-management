from datetime import datetime, time

from sqlalchemy import Boolean, CheckConstraint, DateTime, SmallInteger, String, Time, func
from sqlalchemy.orm import Mapped, mapped_column

from membership_management.data.database import NonTenantBase


class Church(NonTenantBase):
    """A church: the tenant (multi-tenancy spec, rule 1) and its settings (rule 20).

    Not tenant data itself, so it has no `church_id`: the worker reads every church (the reminder
    trigger walks them) and no Row Level Security policy covers it. `id` is auth-server's organization
    id (`petra-managua` for the first one), a plain string with no foreign key across services.
    Created and updated by auth-server's scripts through `PUT /internal/churches/{id}`.
    """

    __tablename__ = "churches"
    __table_args__ = (
        CheckConstraint("report_reminder_day BETWEEN 1 AND 7", name="report_reminder_day_valid"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # IANA name; every date-only "today" of the church is computed in it.
    timezone: Mapped[str] = mapped_column(String(64))
    # Whether the church runs guest small groups (guest-small-groups spec, rule 1).
    guest_groups_enabled: Mapped[bool] = mapped_column(Boolean)
    # The weekly report reminder (report-reminder-emails spec, rule 1): ISO weekday (1 = Monday ..
    # 7 = Sunday) and the local time of day in `timezone`.
    report_reminder_day: Mapped[int] = mapped_column(SmallInteger)
    report_reminder_time: Mapped[time] = mapped_column(Time)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        return f"<Church(id={self.id})>"
