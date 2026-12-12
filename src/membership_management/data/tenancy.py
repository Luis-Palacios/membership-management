"""The tenant context (multi-tenancy spec, rules 23 and 26): which church the code is working for.

A context variable holds the current church. Two things read it:

- every ORM SELECT, UPDATE and DELETE on a tenant model is filtered by `church_id` (the
  `do_orm_execute` listener in `data/database.py`), so a query that says nothing about the church
  still only sees this church's rows, and another church's id is just not found;
- every INSERT without an explicit `church_id` gets the current church (`church_id` column default),
  ORM and Core alike.

It is set once per unit of work: by the API's tenant dependency from the JWT's `church` claim
(`api/tenant.py`), and by the worker around each church it handles. No context means no rows (the
filter compares with NULL) and a refused insert: fail closed, like the Row Level Security that
will sit under it. Raw SQL (`text(...)`) and Core statements on a `Table` bypass the ORM filter and
must name `church_id` themselves.
"""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from membership_management.data.churches.models import Church


class NoCurrentChurchError(RuntimeError):
    """Code that needs a church ran with none set (a bug: a route without the tenant dependency, a
    worker step outside `use_church`)."""


@dataclass(frozen=True)
class ChurchContext:
    """The current church and the settings code reads from it, copied from the `churches` row so a
    request reads the row once."""

    id: str
    timezone: str
    guest_groups_enabled: bool
    report_reminder_day: int
    report_reminder_time: time

    @classmethod
    def of(cls, church: "Church") -> "ChurchContext":
        return cls(
            id=church.id,
            timezone=church.timezone,
            guest_groups_enabled=church.guest_groups_enabled,
            report_reminder_day=church.report_reminder_day,
            report_reminder_time=church.report_reminder_time,
        )


_current: ContextVar[ChurchContext | None] = ContextVar("current_church", default=None)


def current_church() -> ChurchContext:
    church = _current.get()
    if church is None:
        raise NoCurrentChurchError("no current church: set one with use_church() or the tenant dependency")
    return church


def current_church_id_or_none() -> str | None:
    church = _current.get()
    return church.id if church is not None else None


def church_id_for_insert() -> str:
    """The `church_id` column's default: the current church, or an error rather than a stray row."""
    return current_church().id


def set_current_church(church: "Church | ChurchContext") -> Token[ChurchContext | None]:
    """Set the current church for the rest of this context (the API request's). `reset_current_church`
    undoes it. Prefer `use_church`."""
    return _current.set(church if isinstance(church, ChurchContext) else ChurchContext.of(church))


def reset_current_church(token: Token[ChurchContext | None]) -> None:
    _current.reset(token)


@contextmanager
def use_church(church: "Church | ChurchContext") -> Generator[ChurchContext]:
    """Work as this church inside the block (worker steps, scripts, tests)."""
    token = set_current_church(church)
    try:
        yield current_church()
    finally:
        reset_current_church(token)
