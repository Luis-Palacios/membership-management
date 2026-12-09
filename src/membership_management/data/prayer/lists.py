"""The Prayer page's list and counts, and the rows both it and a request's page are built from (rules
23 to 25). Every read is filtered in SQL by `prayer_visible_condition`."""

import base64
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session, joinedload

from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.prayer.errors import PrayerInvalidError
from membership_management.data.prayer.models import (
    PrayerRequest,
    PrayerRequestUpdate,
    PrayerStatus,
    PrayerUpdateKind,
)
from membership_management.data.prayer.queries import (
    needs_update_condition,
    prayer_changeable_condition,
    prayer_deletable_condition,
    prayer_visible_condition,
    search_condition,
)
from membership_management.data.small_groups.report_items import (
    Segment,
    tagged_people,
    text_to_segments,
)
from membership_management.data.small_groups.results import PersonKey
from membership_management.data.small_groups.services import tagged_person_rows

Tab = Literal["praying", "answered", "needsUpdate", "all"]
TABS: tuple[Tab, ...] = ("praying", "answered", "needsUpdate", "all")
PAGE_SIZE = 25
# Largest id Postgres `integer` holds: a cursor past it is malformed, not a 500.
_MAX_ID = 2_147_483_647


@dataclass(frozen=True)
class PrayerFilters:
    """The filters of rule 24 that apply to every tab and to the counts."""

    group_id: int | None = None
    no_group: bool = False
    mine: bool = False
    q: str | None = None


@dataclass(frozen=True)
class PrayerRow:
    """A request with what the viewer may do to it and the newest note on it."""

    request: PrayerRequest
    segments: list[Segment]
    can_change: bool
    can_delete: bool
    needs_update: bool
    last_note: PrayerRequestUpdate | None


def base_filters(viewer: PrayerViewer, flt: PrayerFilters) -> list[ColumnElement[bool]]:
    """The access function, then group, *Mine* and the search (rule 24)."""
    filters: list[ColumnElement[bool]] = [prayer_visible_condition(viewer)]
    if flt.no_group:
        filters.append(PrayerRequest.small_group_id.is_(None))
    elif flt.group_id is not None:
        filters.append(PrayerRequest.small_group_id == flt.group_id)
    if flt.mine:
        mine = [PrayerRequest.author_user_id == viewer.user_id]
        if viewer.led_group_ids:
            mine.append(PrayerRequest.small_group_id.in_(viewer.led_group_ids))
        filters.append(or_(*mine))
    if flt.q:
        filters.append(search_condition(flt.q))
    return filters


def _tab_filter(
    viewer: PrayerViewer, tab: Tab, cutoff: datetime, answered_range: tuple[date, date] | None
) -> list[ColumnElement[bool]]:
    if tab == "praying":
        return [PrayerRequest.status == PrayerStatus.PRAYING]
    if tab == "answered":
        filters: list[ColumnElement[bool]] = [PrayerRequest.status == PrayerStatus.ANSWERED]
        if answered_range is not None:
            filters.append(PrayerRequest.answered_on.between(*answered_range))
        return filters
    if tab == "needsUpdate":
        # Rule 23: only the ones the viewer can change.
        return [needs_update_condition(cutoff), prayer_changeable_condition(viewer)]
    return []


def _sort(tab: Tab) -> tuple[InstrumentedAttribute[Any], bool]:
    """The tab's sort column and whether it runs newest first (the id breaks ties the same way)."""
    if tab == "answered":
        return PrayerRequest.answered_on, True
    if tab == "needsUpdate":
        return PrayerRequest.last_activity_at, False  # the quietest first
    return PrayerRequest.last_activity_at, True


def _encode(value: date | datetime | None, request_id: int) -> str:
    raw = json.dumps([value.isoformat() if value is not None else None, request_id]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(tab: Tab, cursor: str) -> tuple[date | datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value, request_id = json.loads(raw)
        parsed = date.fromisoformat(value) if tab == "answered" else datetime.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise PrayerInvalidError("cursor", "Invalid cursor.") from exc
    if isinstance(request_id, bool) or not isinstance(request_id, int) or not 0 < request_id <= _MAX_ID:
        raise PrayerInvalidError("cursor", "Invalid cursor.")
    return parsed, request_id


def list_requests(
    session: Session,
    viewer: PrayerViewer,
    tab: Tab,
    flt: PrayerFilters,
    *,
    cutoff: datetime,
    answered_range: tuple[date, date] | None,
    cursor: str | None,
    limit: int = PAGE_SIZE,
) -> tuple[list[PrayerRow], str | None]:
    """One page of the tab, keyset-paged: `(rows, next cursor)`. The cursor encodes the sort value and id
    of the last row, so rows added meanwhile never shift a page."""
    filters = [*base_filters(viewer, flt), *_tab_filter(viewer, tab, cutoff, answered_range)]
    column, newest_first = _sort(tab)
    if cursor is not None:
        value, request_id = _decode(tab, cursor)
        if newest_first:
            filters.append(or_(column < value, and_(column == value, PrayerRequest.id < request_id)))
        else:
            filters.append(or_(column > value, and_(column == value, PrayerRequest.id > request_id)))
    order = (
        (column.desc(), PrayerRequest.id.desc()) if newest_first else (column.asc(), PrayerRequest.id.asc())
    )
    rows = session.execute(
        select(
            PrayerRequest,
            prayer_changeable_condition(viewer).label("can_change"),
            prayer_deletable_condition(viewer).label("can_delete"),
        )
        .options(
            joinedload(PrayerRequest.small_group),
            joinedload(PrayerRequest.author),
            joinedload(PrayerRequest.source_report),
        )
        .where(*filters)
        .order_by(*order)
        .limit(limit + 1)
    ).all()
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit and page:
        last = page[-1][0]
        next_cursor = _encode(last.answered_on if tab == "answered" else last.last_activity_at, last.id)
    return build_rows(session, [(r[0], bool(r[1]), bool(r[2])) for r in page], cutoff), next_cursor


def build_rows(
    session: Session, found: Sequence[tuple[PrayerRequest, bool, bool]], cutoff: datetime
) -> list[PrayerRow]:
    """Rows for already loaded requests: current names in the text and each one's newest note, in two
    queries however many there are."""
    if not found:
        return []
    ids = [request.id for request, _, _ in found]
    tagged = {person for request, _, _ in found for person in tagged_people(request.text)}
    names = {person: row.name for person, row in tagged_person_rows(session, tagged).items()}
    notes = _last_notes(session, ids)
    return [
        PrayerRow(
            request=request,
            segments=text_to_segments(request.text, names),
            can_change=can_change,
            can_delete=can_delete,
            needs_update=is_stale(request, cutoff),
            last_note=notes.get(request.id),
        )
        for request, can_change, can_delete in found
    ]


def is_stale(request: PrayerRequest, cutoff: datetime) -> bool:
    """Rule 15 for one loaded request (the SQL form is `needs_update_condition`)."""
    return (
        request.status == PrayerStatus.PRAYING
        and request.last_activity_at < cutoff
        and (request.small_group is None or request.small_group.closed_at is None)
    )


def _last_notes(session: Session, ids: list[int]) -> dict[int, PrayerRequestUpdate]:
    rows = session.scalars(
        select(PrayerRequestUpdate)
        .options(joinedload(PrayerRequestUpdate.author))
        .where(
            PrayerRequestUpdate.prayer_request_id.in_(ids), PrayerRequestUpdate.kind == PrayerUpdateKind.NOTE
        )
        .distinct(PrayerRequestUpdate.prayer_request_id)
        .order_by(
            PrayerRequestUpdate.prayer_request_id,
            PrayerRequestUpdate.created_at.desc(),
            PrayerRequestUpdate.id.desc(),
        )
    )
    return {note.prayer_request_id: note for note in rows}


def person_keys(request: PrayerRequest) -> set[PersonKey]:
    return set(tagged_people(request.text))


def stream_of(session: Session, request_id: int) -> list[PrayerRequestUpdate]:
    """A request's stream (rule 14): notes and events, newest first."""
    return list(
        session.scalars(
            select(PrayerRequestUpdate)
            .options(joinedload(PrayerRequestUpdate.author))
            .where(PrayerRequestUpdate.prayer_request_id == request_id)
            .order_by(PrayerRequestUpdate.created_at.desc(), PrayerRequestUpdate.id.desc())
        )
    )


def request_counts(
    session: Session, viewer: PrayerViewer, flt: PrayerFilters, *, cutoff: datetime
) -> dict[str, int]:
    """The numbers on the tabs (rule 23), filtered by group, *Mine* and the search but never by tab or the
    *Answered* range. *Needs an update* counts only what the viewer can change."""
    row = session.execute(
        select(
            func.count().filter(PrayerRequest.status == PrayerStatus.PRAYING),
            func.count().filter(PrayerRequest.status == PrayerStatus.ANSWERED),
            func.count().filter(and_(needs_update_condition(cutoff), prayer_changeable_condition(viewer))),
            func.count(),
        ).where(*base_filters(viewer, flt))
    ).one()
    return {"praying": row[0], "answered": row[1], "needsUpdate": row[2], "all": row[3]}
