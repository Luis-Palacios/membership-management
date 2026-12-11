"""Dates where the church is. The timezone is the church's own (`churches.timezone`, multi-tenancy spec,
rule 20): by default the current church's (the tenant context), or pass `timezone` explicitly."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from membership_management.data.tenancy import current_church


def church_timezone() -> str:
    """The current church's IANA timezone."""
    return current_church().timezone


def church_today(timezone: str | None = None) -> date:
    """Today's date where the church is, not in UTC: the single source of "today" for the API."""
    return datetime.now(ZoneInfo(timezone or church_timezone())).date()


def church_now(timezone: str | None = None) -> datetime:
    """The wall-clock date and time where the church is, without a time zone: for comparing with a
    church date plus a time of day (a care log plan's `occurred_on` and `occurred_at_time`)."""
    return datetime.now(ZoneInfo(timezone or church_timezone())).replace(tzinfo=None)


def church_date(moment: datetime, timezone: str | None = None) -> date:
    """The date `moment` falls on where the church is."""
    return moment.astimezone(ZoneInfo(timezone or church_timezone())).date()
