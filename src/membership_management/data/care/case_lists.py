"""The Care lists, counts and prayer summaries (care spec, Part 2, rules 32, 39). Every list is filtered in
SQL by `care_visible_condition` (rule 18); the prayer summaries are the one place that reaches cares the
caller can't open, and then they carry no care."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from sqlalchemy import ColumnElement, and_, case, exists, false, func, or_, select, true
from sqlalchemy.orm import Session, joinedload

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.case_services import care_query
from membership_management.data.care.models import (
    CareCase,
    CareCaseEvent,
    CareCaseLink,
    CareCaseOwner,
    CareCasePerson,
    CareCaseRead,
    CareLogEntry,
    CareStatus,
)
from membership_management.data.care.queries import (
    care_log_visible_condition,
    care_visible_condition,
    linked_cares_query,
    owned_by_condition,
)
from membership_management.data.members.models import Member
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.models import SmallGroup, SmallGroupMember
from membership_management.data.small_groups.queries import people_current_groups_query
from membership_management.data.small_groups.results import PersonGroup, PersonGroupRow, PersonKey, person_key

Tab = Literal["attention", "open", "unread", "closed"]
TABS: tuple[Tab, ...] = ("attention", "open", "unread", "closed")
PREVIEW_CHARS = 140
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 25
_ACTIVE = (CareStatus.OPEN, CareStatus.MONITORING)


def _owned_by(user_id: str) -> ColumnElement[bool]:
    return owned_by_condition(user_id)


def _has_owner() -> ColumnElement[bool]:
    return exists().where(CareCaseOwner.care_case_id == CareCase.id)


def _not_closed() -> ColumnElement[bool]:
    return CareCase.status != CareStatus.CLOSED


def _overdue(today: date) -> ColumnElement[bool]:
    return CareCase.next_check_in_on < today


def _due(today: date) -> ColumnElement[bool]:
    return CareCase.next_check_in_on == today


def _unread(user_id: str) -> ColumnElement[bool]:
    """Rule 28: someone else's update after the caller's read mark (or none yet)."""
    read_at = (
        select(CareCaseRead.last_read_at)
        .where(CareCaseRead.care_case_id == CareCase.id, CareCaseRead.user_id == user_id)
        .scalar_subquery()
    )
    return and_(
        CareCase.last_activity_by_user_id != user_id,
        or_(read_at.is_(None), read_at < CareCase.last_activity_at),
    )


def _attention(viewer: CareLogViewer, today: date) -> ColumnElement[bool]:
    """Rule 39: no owner; the caller's own cares overdue, due or urgent; with `care: all`, everyone's."""
    needs_a_look = or_(_overdue(today), _due(today), CareCase.urgent)
    mine = true() if viewer.care_all else _owned_by(viewer.user_id)
    return and_(_not_closed(), or_(~_has_owner(), and_(mine, needs_a_look)))


def _in_group(group_id: int) -> ColumnElement[bool]:
    """A person on the care is active in this group today."""
    active = (SmallGroupMember.small_group_id == group_id, SmallGroupMember.left_at.is_(None))
    return exists().where(
        CareCasePerson.care_case_id == CareCase.id,
        or_(
            CareCasePerson.member_id.in_(select(SmallGroupMember.member_id).where(*active)),
            CareCasePerson.guest_id.in_(select(SmallGroupMember.guest_id).where(*active)),
        ),
    )


def _list_filters(
    viewer: CareLogViewer,
    tab: Tab,
    *,
    today: date,
    mine: bool,
    urgent: bool,
    group_id: int | None,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = [care_visible_condition(viewer)]
    if tab == "attention":
        filters.append(_attention(viewer, today))
    elif tab == "open":
        filters.append(CareCase.status.in_(_ACTIVE))
    elif tab == "unread":
        filters.append(_unread(viewer.user_id))
    else:
        filters.append(CareCase.status == CareStatus.CLOSED)
    if mine:
        filters.append(_owned_by(viewer.user_id))
    if urgent:
        filters.append(CareCase.urgent.is_(True))
    if group_id is not None:
        filters.append(_in_group(group_id))
    return filters


def _list_order(tab: Tab, today: date) -> list[ColumnElement]:
    if tab == "closed":
        return [CareCase.closed_at.desc(), CareCase.id.desc()]
    if tab == "attention":
        # Rule 39: urgent first, then overdue, due, later; inside a rank the earliest check-in date first,
        # ownerless ahead of owned; then the newest activity.
        rank = case(
            (CareCase.urgent.is_(True), 0),
            (_overdue(today), 1),
            (_due(today), 2),
            else_=3,
        )
        return [
            rank,
            CareCase.next_check_in_on.asc().nulls_last(),
            _has_owner().asc(),
            CareCase.last_activity_at.desc(),
            CareCase.id.desc(),
        ]
    return [CareCase.last_activity_at.desc(), CareCase.id.desc()]


def list_care_ids(
    session: Session,
    viewer: CareLogViewer,
    tab: Tab,
    *,
    today: date,
    mine: bool,
    urgent: bool,
    group_id: int | None,
    page: int,
    page_size: int,
) -> tuple[list[int], int]:
    """One page of care ids for the tab, and the total over every page."""
    filters = _list_filters(viewer, tab, today=today, mine=mine, urgent=urgent, group_id=group_id)
    total = session.scalar(select(func.count()).select_from(CareCase).where(*filters)) or 0
    ids = session.scalars(
        select(CareCase.id)
        .where(*filters)
        .order_by(*_list_order(tab, today))
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return list(ids), total


@dataclass(frozen=True)
class CareCounts:
    attention: int
    open: int
    unread: int
    prayer: int
    closed: int
    badge: int


def care_counts(session: Session, viewer: CareLogViewer, *, today: date) -> CareCounts:
    """The numbers on the tabs and the sidebar badge (rule 39), none filtered by `mine` / `urgent` /
    `groupId`. The badge is the caller's own cares overdue or due, and with `care: all` the ones with no
    owner; a leader's badge never counts other people's cares."""
    visible = care_visible_condition(viewer)
    owned = _owned_by(viewer.user_id)
    badge = or_(and_(owned, or_(_overdue(today), _due(today))), ~_has_owner() if viewer.care_all else false())
    row = session.execute(
        select(
            func.count().filter(_attention(viewer, today)),
            func.count().filter(CareCase.status.in_(_ACTIVE)),
            func.count().filter(_unread(viewer.user_id)),
            func.count().filter(CareCase.status == CareStatus.CLOSED),
            func.count().filter(and_(_not_closed(), badge)),
        ).where(visible)
    ).one()
    prayer = session.scalar(select(func.count()).select_from(CareCase).where(*_prayer_filters(viewer)))
    return CareCounts(
        attention=row[0], open=row[1], unread=row[2], closed=row[3], badge=row[4], prayer=prayer or 0
    )


def _about_the_caller(viewer: CareLogViewer) -> ColumnElement[bool]:
    """The care's people include the caller's own member (rule 18's "never about yourself")."""
    if viewer.member_id is None:
        return false()
    return exists().where(
        CareCasePerson.care_case_id == CareCase.id, CareCasePerson.member_id == viewer.member_id
    )


def _prayer_filters(viewer: CareLogViewer) -> list[ColumnElement[bool]]:
    """Shared summaries of active cares; one about the caller is hidden from them unless `care: all`."""
    filters = [CareCase.prayer_summary.is_not(None), CareCase.status.in_(_ACTIVE)]
    if not viewer.care_all:
        filters.append(~_about_the_caller(viewer))
    return filters


@dataclass(frozen=True)
class PrayerSummary:
    text: str
    shared_by: Member | None
    shared_at: datetime
    # Only when the caller can open the care (rule 32): no id or title otherwise.
    care_id: int | None
    care_title: str | None


def prayer_summaries(session: Session, viewer: CareLogViewer) -> list[PrayerSummary]:
    """Every shared prayer summary of an open or monitoring care, whatever the caller can open (rule 32),
    newest shared first."""
    can_open = care_visible_condition(viewer)
    rows = session.execute(
        select(CareCase, can_open.label("can_open"))
        .options(joinedload(CareCase.prayer_summary_by))
        .where(*_prayer_filters(viewer))
        .order_by(CareCase.prayer_summary_at.desc(), CareCase.id.desc())
    ).all()
    summaries: list[PrayerSummary] = []
    for care, opens in rows:
        if care.prayer_summary is None or care.prayer_summary_at is None:  # pragma: no cover - the filter
            continue
        summaries.append(
            PrayerSummary(
                text=care.prayer_summary,
                shared_by=care.prayer_summary_by,
                shared_at=care.prayer_summary_at,
                care_id=care.id if opens else None,
                care_title=care.title if opens else None,
            )
        )
    return summaries


# --- Rows ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LastUpdate:
    at: datetime
    by_member_id: int | None
    by_name: str | None
    text: str | None
    event_kind: str | None


@dataclass(frozen=True)
class CareRow:
    care: CareCase
    groups: list[PersonGroup]
    last_update: LastUpdate | None


def _clamp(text: str | None) -> str | None:
    if text is None:
        return None
    text = " ".join(text.split())
    return text if len(text) <= PREVIEW_CHARS else text[: PREVIEW_CHARS - 1].rstrip() + "…"


def _latest_events(session: Session, care_ids: list[int]) -> dict[int, CareCaseEvent]:
    rows = session.scalars(
        select(CareCaseEvent)
        .options(joinedload(CareCaseEvent.by_member))
        .where(CareCaseEvent.care_case_id.in_(care_ids))
        .distinct(CareCaseEvent.care_case_id)
        .order_by(CareCaseEvent.care_case_id, CareCaseEvent.created_at.desc(), CareCaseEvent.id.desc())
    )
    return {event.care_case_id: event for event in rows}


def _latest_entries(session: Session, viewer: CareLogViewer, care_ids: list[int]) -> dict[int, CareLogEntry]:
    """The newest entry inside each care that the caller sees."""
    rows = session.scalars(
        select(CareLogEntry)
        .options(joinedload(CareLogEntry.author))
        .where(
            CareLogEntry.care_case_id.in_(care_ids),
            CareLogEntry.deleted_at.is_(None),
            care_log_visible_condition(viewer),
        )
        .distinct(CareLogEntry.care_case_id)
        .order_by(CareLogEntry.care_case_id, CareLogEntry.created_at.desc(), CareLogEntry.id.desc())
    )
    return {entry.care_case_id: entry for entry in rows if entry.care_case_id is not None}


def care_rows(session: Session, viewer: CareLogViewer, care_ids: list[int]) -> list[CareRow]:
    """The cares in `care_ids` order, with the open groups of their people and the newest thing in each
    (an entry the caller sees, or an event)."""
    if not care_ids:
        return []
    cares = {c.id: c for c in session.scalars(care_query().where(CareCase.id.in_(care_ids)))}
    people: set[PersonKey] = {
        person_key(p.member_id, p.guest_id) for care in cares.values() for p in care.people
    }
    groups_by_person: dict[PersonKey, list[PersonGroup]] = {}
    for row in all_as(
        session,
        people_current_groups_query(
            frozenset(i for k, i in people if k == "member"), frozenset(i for k, i in people if k == "guest")
        ),
        PersonGroupRow,
    ):
        groups_by_person.setdefault(person_key(row.member_id, row.guest_id), []).append(
            PersonGroup(row.id, row.name, row.audience, row.role)
        )
    events = _latest_events(session, care_ids)
    entries = _latest_entries(session, viewer, care_ids)
    result: list[CareRow] = []
    for care_id in care_ids:
        care = cares.get(care_id)
        if care is None:  # pragma: no cover - a row can't disappear inside one request
            continue
        seen: dict[int, PersonGroup] = {}
        for person in care.people:
            for group in groups_by_person.get(person_key(person.member_id, person.guest_id), []):
                seen.setdefault(group.id, group)
        result.append(
            CareRow(
                care=care,
                groups=sorted(seen.values(), key=lambda g: (g.name, g.id)),
                last_update=_last_update(events.get(care_id), entries.get(care_id)),
            )
        )
    return result


def _last_update(event: CareCaseEvent | None, entry: CareLogEntry | None) -> LastUpdate | None:
    if entry is not None and (event is None or entry.created_at >= event.created_at):
        return LastUpdate(
            at=entry.created_at,
            by_member_id=entry.author_member_id,
            by_name=entry.author.name,
            text=_clamp(entry.text),
            event_kind=None,
        )
    if event is not None:
        return LastUpdate(
            at=event.created_at,
            by_member_id=event.by_member_id,
            by_name=event.by_member.name if event.by_member is not None else None,
            text=None,
            event_kind=event.kind.value,
        )
    return None


@dataclass(frozen=True)
class LinkedCare:
    """A care the caller can open that is linked to a report's row, section or thread (rule 37)."""

    report_id: int
    kind: str
    member_id: int | None
    guest_id: int | None
    section: str | None
    conversation_id: int | None
    care_id: int
    care_title: str
    care_status: CareStatus
    # The link itself, so the API can check the caller may open its source (rules 12, 36).
    link: CareCaseLink


def linked_cares(session: Session, viewer: CareLogViewer, report_ids: list[int]) -> list[LinkedCare]:
    """Which cares are linked to these reports, only those the caller can open (nothing otherwise)."""
    return [
        LinkedCare(
            link=row.CareCaseLink,
            care_status=row.care_status,
            report_id=row.report_id,
            kind=row.CareCaseLink.source_kind.value,
            member_id=row.CareCaseLink.source_member_id,
            guest_id=row.CareCaseLink.source_guest_id,
            section=str(row.CareCaseLink.source_section) if row.CareCaseLink.source_section else None,
            conversation_id=row.CareCaseLink.source_conversation_id,
            care_id=row.care_id,
            care_title=row.care_title,
        )
        for row in session.execute(linked_cares_query(viewer, report_ids))
    ]


def read_marks(session: Session, care_ids: list[int], user_id: str) -> dict[int, datetime]:
    """The caller's read mark of each of these cares (none for a care they never read)."""
    rows = session.execute(
        select(CareCaseRead.care_case_id, CareCaseRead.last_read_at).where(
            CareCaseRead.care_case_id.in_(care_ids), CareCaseRead.user_id == user_id
        )
    )
    return {care_id: read_at for care_id, read_at in rows}


def group_exists(session: Session, group_id: int) -> bool:
    return session.scalar(select(SmallGroup.id).where(SmallGroup.id == group_id)) is not None
