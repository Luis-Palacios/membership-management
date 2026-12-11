"""Reading and writing the `churches` table (multi-tenancy spec, rule 20)."""

from datetime import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from membership_management.data.churches.models import Church


class InvalidTimezoneError(ValueError):
    """The timezone isn't an IANA name (`America/Managua`)."""


def is_valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def get_church(session: Session, church_id: str) -> Church | None:
    return session.get(Church, church_id)


def list_churches(session: Session) -> list[Church]:
    """Every church, oldest id first: what the worker walks."""
    return list(session.scalars(select(Church).order_by(Church.id)))


def upsert_church(
    session: Session,
    church_id: str,
    *,
    timezone: str,
    guest_groups_enabled: bool,
    report_reminder_day: int,
    report_reminder_time: time,
) -> Church:
    """Create the church or update its settings. Raises `InvalidTimezoneError`. Doesn't commit."""
    if not is_valid_timezone(timezone):
        raise InvalidTimezoneError(timezone)
    values = {
        "timezone": timezone,
        "guest_groups_enabled": guest_groups_enabled,
        "report_reminder_day": report_reminder_day,
        "report_reminder_time": report_reminder_time,
    }
    statement = insert(Church).values(id=church_id, **values)
    session.execute(
        statement.on_conflict_do_update(index_elements=[Church.id], set_={**values, "updated_at": func.now()})
    )
    return session.get_one(Church, church_id, populate_existing=True)
