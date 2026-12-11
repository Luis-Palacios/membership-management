"""Cares (care spec, Part 2): starting, editing, status and check-ins, owners and read marks. Every write
locks the care's row, re-reads it, checks the rules against what is there, writes the events and the
activity, and commits. Who may open a care is `queries.care_visible_condition` (rule 18); who manages it
(owner, or `care: all`) is `is_manager`. The routes decide who may ask; nothing here asks auth-server."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal, TypedDict

from sqlalchemy import Select, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, joinedload, selectinload

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.conversation_services import InsideCareError, has_conversation
from membership_management.data.care.models import (
    CareCase,
    CareCaseEvent,
    CareCaseLink,
    CareCaseOwner,
    CareCasePerson,
    CareCaseRead,
    CareCaseRevision,
    CareEventKind,
    CareLogEntry,
    CareLogSourceKind,
    CareLogStatus,
    CareStatus,
    CareVisibility,
)
from membership_management.data.care.queries import (
    care_can_open_query,
    care_log_entry_visible_query,
    care_log_visible_condition,
)
from membership_management.data.care.results import CareLogFields, SourceInput
from membership_management.data.care.services import (
    CareLogInvalidError,
    add_share,
    build_entry,
    care_person_keys,
    check_participants,
    check_people,
    get_entry,
    load_entries,
    validate_fields,
)
from membership_management.data.members.models import Member, MemberStatus
from membership_management.data.members.queries import member_name_match
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.models import ReportConversation
from membership_management.data.small_groups.queries import people_query
from membership_management.data.small_groups.results import PersonKey, TaggedPersonRow, person_key

# Care spec rules 14, 23, 24, 32.
MAX_TITLE = 120
MAX_DESCRIPTION = 4000
MAX_OTHERS = 200
MAX_PRAYER = 280
MAX_CLOSING_NOTE = 4000
MAX_CARE_PEOPLE = 20
MAX_OWNERS = 10
# Rule 23: the dates the forms suggest (in days), so staff-app keeps no copy of the numbers.
CHECK_IN_SUGGESTION_DAYS = {"urgent": 3, "open": 14, "monitoring": 30}

CheckIn = Literal["overdue", "due", "later", "none"]


class CareConflictError(Exception):
    """A 409 with a `code`: `has_owner`, `already_owner`, `closed`, `already_linked`, `in_care`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CareForbiddenError(Exception):
    """A 403 with a `code`: `owner` (an owner-only action), `author`, `care_update`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CareNotFoundError(Exception):
    """The care, owner or link doesn't exist (or isn't the care's): a plain 404."""


class CareChanges(TypedDict, total=False):
    """What an edit may change (rule 30): only the keys present are touched."""

    title: str
    description: str
    others: str | None
    people: list[PersonKey]
    visibility: CareVisibility
    urgent: bool
    prayer_summary: str | None


@dataclass(frozen=True)
class CareStart:
    """A care as the starter filled it in."""

    title: str
    description: str
    people: list[PersonKey]
    others: str | None
    visibility: CareVisibility | None
    urgent: bool
    next_check_in_on: date | None
    prayer_summary: str | None


def check_in_state(next_check_in_on: date | None, today: date) -> CheckIn:
    """Rule 23: overdue before church today, due on the day, later after it; none once closed."""
    if next_check_in_on is None:
        return "none"
    if next_check_in_on < today:
        return "overdue"
    return "due" if next_check_in_on == today else "later"


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _db_now(session: Session) -> datetime:
    return session.execute(select(func.clock_timestamp())).scalar_one()


def care_people_viewer(viewer: CareLogViewer) -> CareLogViewer:
    """Rule 16: starting a care is about people in the caller's scope, like rule 7, with `care: all`
    standing where `careLog: all` does for entries."""
    return replace(viewer, sees_all=viewer.care_all)


def care_query() -> Select[tuple[CareCase]]:
    return select(CareCase).options(
        selectinload(CareCase.people).options(
            joinedload(CareCasePerson.member), joinedload(CareCasePerson.guest)
        ),
        selectinload(CareCase.owners).joinedload(CareCaseOwner.member),
        joinedload(CareCase.started_by),
        joinedload(CareCase.prayer_summary_by),
    )


def get_care(session: Session, care_id: int) -> CareCase | None:
    return session.scalars(care_query().where(CareCase.id == care_id)).one_or_none()


def care_can_open(session: Session, viewer: CareLogViewer, care_id: int) -> bool:
    """Rule 18 for one care, by the same condition the lists use."""
    return session.scalar(care_can_open_query(viewer, care_id)) is not None


def is_owner(care: CareCase, user_id: str) -> bool:
    """Through the account link (rule 21): the owner's member is linked to this user today."""
    return any(owner.member.user_id == user_id for owner in care.owners)


def is_manager(viewer: CareLogViewer, care: CareCase) -> bool:
    """Rule 18: manage = an owner or `care: all` (the route also asks for `care: update`)."""
    return viewer.care_all or is_owner(care, viewer.user_id)


def _lock_care(session: Session, care_id: int) -> CareCase:
    """Lock the care's row and read it again with its people and owners, so what is decided next is what is
    there now. Cares are never deleted, so a missing row is a plain 404."""
    locked = session.scalar(select(CareCase.id).where(CareCase.id == care_id).with_for_update())
    if locked is None:
        raise CareNotFoundError
    care = session.scalars(
        care_query().where(CareCase.id == care_id).execution_options(populate_existing=True)
    ).one()
    return care


def _require_manager(viewer: CareLogViewer, care: CareCase) -> None:
    if not is_manager(viewer, care):
        raise CareForbiddenError("owner", "Only an owner of this care, or an elder, can do this.")


def touch(care: CareCase, *, user_id: str, now: datetime) -> None:
    """Rule 28: the care has an update by `user_id`; never moved back."""
    care.last_activity_at = max(now, care.last_activity_at)
    care.last_activity_by_user_id = user_id


def add_event(
    session: Session,
    care: CareCase,
    kind: CareEventKind,
    data: Mapping[str, Any],
    *,
    user_id: str,
    member_id: int | None,
    now: datetime,
) -> CareCaseEvent:
    """Rule 29: a stream event, written by the server in the transaction of the change it records."""
    event = CareCaseEvent(
        care_case_id=care.id,
        kind=kind,
        data=dict(data),
        by_user_id=user_id,
        by_member_id=member_id,
        created_at=now,
    )
    session.add(event)
    touch(care, user_id=user_id, now=now)
    return event


def _revise(
    session: Session, care: CareCase, field: str, value: str | None, user_id: str, now: datetime
) -> None:
    session.add(
        CareCaseRevision(care_case_id=care.id, field=field, value=value, by_user_id=user_id, created_at=now)
    )


# --- Validation ---------------------------------------------------------------------------------


def _title(value: str) -> str:
    title = value.strip()
    if not title:
        raise CareLogInvalidError("title", "Give the care a title.")
    if len(title) > MAX_TITLE:
        raise CareLogInvalidError("title", f"The title can't be longer than {MAX_TITLE} characters.")
    return title


def _description(value: str) -> str:
    description = value.strip()
    if not description:
        raise CareLogInvalidError("description", "Say what is going on.")
    if len(description) > MAX_DESCRIPTION:
        raise CareLogInvalidError(
            "description", f"The description can't be longer than {MAX_DESCRIPTION} characters."
        )
    return description


def _others(value: str | None) -> str | None:
    others = _clean(value)
    if others is not None and len(others) > MAX_OTHERS:
        raise CareLogInvalidError("others", f"Others can't be longer than {MAX_OTHERS} characters.")
    return others


def _prayer(value: str | None) -> str | None:
    text = _clean(value)
    if text is not None and len(text) > MAX_PRAYER:
        raise CareLogInvalidError(
            "prayer_summary", f"The prayer summary can't be longer than {MAX_PRAYER} characters."
        )
    return text


def _people(people: Sequence[PersonKey]) -> list[PersonKey]:
    unique = list(dict.fromkeys(people))
    if not unique:
        raise CareLogInvalidError("people", "Pick at least one person.")
    if len(unique) > MAX_CARE_PEOPLE:
        raise CareLogInvalidError("people", f"A care can be about at most {MAX_CARE_PEOPLE} people.")
    return unique


def _check_in_date(value: date | None, *, today: date) -> date:
    if value is None:
        raise CareLogInvalidError("check_in", "Pick the date of the next check-in.")
    if value < today:
        raise CareLogInvalidError("check_in", "The next check-in can't be in the past.")
    return value


def person_names(session: Session, people: Collection[PersonKey]) -> dict[PersonKey, str]:
    """Names of these members and guests (for the event snapshots)."""
    member_ids = frozenset(i for kind, i in people if kind == "member")
    guest_ids = frozenset(i for kind, i in people if kind == "guest")
    if not people:
        return {}
    return {
        (row.kind, row.id): row.name
        for row in all_as(session, people_query(member_ids, guest_ids), TaggedPersonRow)
    }


def _people_rows(people: Collection[PersonKey]) -> list[CareCasePerson]:
    return [
        CareCasePerson(
            member_id=person_id if kind == "member" else None,
            guest_id=person_id if kind == "guest" else None,
        )
        for kind, person_id in people
    ]


def _person_data(names: Mapping[PersonKey, str], people: Collection[PersonKey]) -> list[dict[str, Any]]:
    return [
        {
            "memberId": i if kind == "member" else None,
            "guestId": i if kind == "guest" else None,
            "name": names.get((kind, i), ""),
        }
        for kind, i in people
    ]


def owner_members(
    session: Session,
    member_ids: Sequence[int],
    allowed_users: Collection[str],
    people_member_ids: Collection[int] = (),
) -> list[Member]:
    """Rules 24, 27 and 43: each must be an active member linked to a user who holds `care: view`
    (`allowed_users`, auth-server's answer), and not one of the care's own people (the person never sees it,
    so they can't follow it). 422 `owner` otherwise."""
    unique = list(dict.fromkeys(member_ids))
    if any(member_id in people_member_ids for member_id in unique):
        raise CareLogInvalidError("owner", "Someone a care is about can't be one of its owners.")
    if len(unique) > MAX_OWNERS:
        raise CareLogInvalidError("owner", f"A care has at most {MAX_OWNERS} owners.")
    members = {m.id: m for m in session.scalars(select(Member).where(Member.id.in_(unique)))}
    result: list[Member] = []
    for member_id in unique:
        member = members.get(member_id)
        if (
            member is None
            or member.status != MemberStatus.ACTIVE
            or member.user_id is None
            or member.user_id not in allowed_users
        ):
            raise CareLogInvalidError("owner", "Pick someone with an account who can follow cares.")
        result.append(member)
    return result


OWNER_OPTIONS_LIMIT = 10


def owner_options(session: Session, allowed_users: Collection[str], text: str) -> list[Member]:
    """Rule 27: active members linked to a user who holds `care: view` (`allowed_users`, auth-server's
    answer), whose name contains `text` when given, by name, at most 10."""
    if not allowed_users:
        return []
    query = select(Member).where(Member.status == MemberStatus.ACTIVE, Member.user_id.in_(allowed_users))
    text = text.strip()
    if text:
        query = query.where(member_name_match(text))
    return list(session.scalars(query.order_by(Member.name, Member.id).limit(OWNER_OPTIONS_LIMIT)))


# --- Writes -------------------------------------------------------------------------------------


def start_care(
    session: Session,
    viewer: CareLogViewer,
    start: CareStart,
    *,
    owners: Sequence[Member],
    user_id: str,
    member_id: int,
    today: date,
    source: SourceInput | None = None,
    entry_id: int | None = None,
) -> int:
    """Rules 14 to 16, 34: validates, checks the people are in the caller's scope, writes the care with its
    people, owners and a `started` event, and returns its id. `source` (a report row, section or thread the
    route checked the caller may see) becomes its first link; `entry_id` moves that care log entry in.
    Starting doesn't give the starter access (rule 18): the caller may not be able to open it afterwards."""
    title = _title(start.title)
    description = _description(start.description)
    others = _others(start.others)
    prayer = _prayer(start.prayer_summary)
    if start.visibility is None:
        raise CareLogInvalidError("visibility", "Choose who can see this care.")
    people = _people(start.people)
    check_in = _check_in_date(start.next_check_in_on, today=today)
    check_people(session, care_people_viewer(viewer), people)
    now = _db_now(session)
    care = CareCase(
        title=title,
        description=description,
        others=others,
        status=CareStatus.OPEN,
        urgent=start.urgent,
        visibility=start.visibility,
        next_check_in_on=check_in,
        prayer_summary=prayer,
        prayer_summary_by_member_id=member_id if prayer is not None else None,
        prayer_summary_at=now if prayer is not None else None,
        started_by_user_id=user_id,
        started_by_member_id=member_id,
        created_at=now,
        last_activity_at=now,
        last_activity_by_user_id=user_id,
        people=_people_rows(people),
        owners=[
            CareCaseOwner(member_id=m.id, user_id=m.user_id or "", added_by_user_id=user_id, added_at=now)
            for m in owners
        ],
    )
    session.add(care)
    session.flush()
    link_id: int | None = None
    if source is not None:
        link = link_row(care.id, source, user_id)
        session.add(link)
        session.flush()
        link_id = link.id
    if entry_id is not None:
        move_entry_in(
            session, viewer, care, entry_id, user_id=user_id, member_id=member_id, now=now, write_event=False
        )
    add_event(
        session,
        care,
        CareEventKind.STARTED,
        {"linkId": link_id, "entryId": entry_id},
        user_id=user_id,
        member_id=member_id,
        now=now,
    )
    for owner in owners:
        add_event(
            session,
            care,
            CareEventKind.OWNERS,
            {"action": "added", "memberId": owner.id, "name": owner.name},
            user_id=user_id,
            member_id=member_id,
            now=now,
        )
    session.flush()
    care_id = care.id
    session.commit()
    return care_id


def update_care(
    session: Session,
    viewer: CareLogViewer,
    care_id: int,
    changes: CareChanges,
    *,
    user_id: str,
    member_id: int,
) -> None:
    """Rules 17, 30, 32: a manager edits the title, description, people, others, visibility, urgent flag
    and prayer summary. A text change keeps the old value in `care_case_revisions` (never returned);
    people, visibility, urgent and the prayer summary write an event. The next check-in is not here."""
    care = _lock_care(session, care_id)
    _require_manager(viewer, care)
    now = _db_now(session)
    if "title" in changes:
        title = _title(changes["title"])
        if title != care.title:
            _revise(session, care, "title", care.title, user_id, now)
            care.title = title
    if "description" in changes:
        description = _description(changes["description"])
        if description != care.description:
            _revise(session, care, "description", care.description, user_id, now)
            care.description = description
    if "others" in changes:
        others = _others(changes["others"])
        if others != care.others:
            _revise(session, care, "others", care.others, user_id, now)
            care.others = others
    if "people" in changes:
        _change_people(
            session, viewer, care, changes["people"], user_id=user_id, member_id=member_id, now=now
        )
    if "visibility" in changes and changes["visibility"] != care.visibility:
        data = {"from": care.visibility.value, "to": changes["visibility"].value}
        care.visibility = changes["visibility"]
        add_event(
            session, care, CareEventKind.VISIBILITY, data, user_id=user_id, member_id=member_id, now=now
        )
    if "urgent" in changes and changes["urgent"] != care.urgent:
        care.urgent = changes["urgent"]
        add_event(
            session,
            care,
            CareEventKind.URGENT,
            {"urgent": care.urgent},
            user_id=user_id,
            member_id=member_id,
            now=now,
        )
    if "prayer_summary" in changes:
        _change_prayer(session, care, _prayer(changes["prayer_summary"]), user_id, member_id, now)
    session.commit()


def _change_people(
    session: Session,
    viewer: CareLogViewer,
    care: CareCase,
    wanted: Sequence[PersonKey],
    *,
    user_id: str,
    member_id: int,
    now: datetime,
) -> None:
    people = _people(wanted)
    current = [person_key(p.member_id, p.guest_id) for p in care.people]
    added = [p for p in people if p not in current]
    removed = [p for p in current if p not in people]
    if not added and not removed:
        return
    owner_members_ids = {o.member_id for o in care.owners}
    if any(kind == "member" and i in owner_members_ids for kind, i in added):
        raise CareLogInvalidError("people", "An owner of this care can't be one of the people it is about.")
    # Only people added now are checked against the caller's scope; the ones already there stay.
    check_people(session, care_people_viewer(viewer), added)
    names = person_names(session, [*added, *removed])
    for row in list(care.people):
        if person_key(row.member_id, row.guest_id) in removed:
            care.people.remove(row)
    care.people.extend(_people_rows(added))
    add_event(
        session,
        care,
        CareEventKind.PEOPLE,
        {"added": _person_data(names, added), "removed": _person_data(names, removed)},
        user_id=user_id,
        member_id=member_id,
        now=now,
    )


def _change_prayer(
    session: Session, care: CareCase, text: str | None, user_id: str, member_id: int, now: datetime
) -> None:
    """Rule 32: setting it shares it (who and when); clearing hides it everywhere."""
    if text == care.prayer_summary:
        return
    _revise(session, care, "prayer_summary", care.prayer_summary, user_id, now)
    action = "cleared" if text is None else "shared" if care.prayer_summary is None else "changed"
    care.prayer_summary = text
    care.prayer_summary_by_member_id = member_id if text is not None else None
    care.prayer_summary_at = now if text is not None else None
    add_event(
        session, care, CareEventKind.PRAYER, {"action": action}, user_id=user_id, member_id=member_id, now=now
    )


def set_status(
    session: Session,
    viewer: CareLogViewer,
    care_id: int,
    *,
    status: CareStatus,
    next_check_in_on: date | None,
    closing_note: str | None,
    user_id: str,
    member_id: int,
    today: date,
) -> None:
    """Rule 22: open and monitoring in any order; closing needs a note; reopening a new check-in date.
    A manager's action."""
    care = _lock_care(session, care_id)
    _require_manager(viewer, care)
    now = _db_now(session)
    previous = care.status
    if status == previous:
        if status == CareStatus.CLOSED:
            raise CareConflictError("closed", "This care is already closed.")
        raise CareLogInvalidError("status", "The care already has that status.")
    if status == CareStatus.CLOSED:
        note = _clean(closing_note)
        if note is None:
            raise CareLogInvalidError("closing_note", "Write a closing note.")
        if len(note) > MAX_CLOSING_NOTE:
            raise CareLogInvalidError(
                "closing_note", f"The closing note can't be longer than {MAX_CLOSING_NOTE} characters."
            )
        care.status = CareStatus.CLOSED
        care.next_check_in_on = None
        care.closed_at = now
        care.closed_by_user_id = user_id
        care.closing_note = note
        add_event(
            session, care, CareEventKind.CLOSED, {"note": note}, user_id=user_id, member_id=member_id, now=now
        )
        session.commit()
        return
    reopening = previous == CareStatus.CLOSED
    if next_check_in_on is None and not reopening:
        date_ = care.next_check_in_on
    else:
        date_ = _check_in_date(next_check_in_on, today=today)
    care.status = status
    care.next_check_in_on = date_
    care.closed_at = None
    care.closed_by_user_id = None
    care.closing_note = None
    data = {"from": previous.value, "to": status.value, "nextCheckInOn": date_.isoformat() if date_ else None}
    kind = CareEventKind.REOPENED if reopening else CareEventKind.STATUS
    add_event(session, care, kind, data, user_id=user_id, member_id=member_id, now=now)
    session.commit()


def take_care(session: Session, care_id: int, *, user_id: str, member: Member) -> None:
    """Rule 25: anyone who can open an unowned care takes it; it clears for everyone."""
    care = _lock_care(session, care_id)
    if care.status == CareStatus.CLOSED:
        raise CareConflictError("closed", "A closed care can't be taken: reopen it first.")
    if care.owners:
        raise CareConflictError("has_owner", "Someone already took this care.")
    if any(p.member_id == member.id for p in care.people):
        raise CareLogInvalidError("owner", "Someone a care is about can't be one of its owners.")
    now = _db_now(session)
    care.owners.append(
        CareCaseOwner(member_id=member.id, user_id=user_id, added_by_user_id=user_id, added_at=now)
    )
    add_event(
        session,
        care,
        CareEventKind.OWNERS,
        {"action": "took", "memberId": member.id, "name": member.name},
        user_id=user_id,
        member_id=member.id,
        now=now,
    )
    session.commit()


def add_owner(
    session: Session,
    viewer: CareLogViewer,
    care_id: int,
    owner: Member,
    *,
    user_id: str,
    member_id: int,
) -> None:
    """Rule 26: a manager adds an owner (an elder steps in next to the leader). The route checked that
    `owner` may follow cares (`owner_members`)."""
    care = _lock_care(session, care_id)
    _require_manager(viewer, care)
    if any(o.member_id == owner.id for o in care.owners):
        raise CareConflictError("already_owner", "They already own this care.")
    if any(p.member_id == owner.id for p in care.people):
        raise CareLogInvalidError("owner", "Someone a care is about can't be one of its owners.")
    if len(care.owners) >= MAX_OWNERS:
        raise CareLogInvalidError("owner", f"A care has at most {MAX_OWNERS} owners.")
    now = _db_now(session)
    care.owners.append(
        CareCaseOwner(member_id=owner.id, user_id=owner.user_id or "", added_by_user_id=user_id, added_at=now)
    )
    add_event(
        session,
        care,
        CareEventKind.OWNERS,
        {"action": "added", "memberId": owner.id, "name": owner.name},
        user_id=user_id,
        member_id=member_id,
        now=now,
    )
    session.commit()


def remove_owner(
    session: Session,
    viewer: CareLogViewer,
    care_id: int,
    owner_member_id: int,
    *,
    user_id: str,
    member_id: int,
) -> None:
    """Rule 26: a manager removes an owner; removing the last one makes it *Needs an owner* again."""
    care = _lock_care(session, care_id)
    _require_manager(viewer, care)
    owner = next((o for o in care.owners if o.member_id == owner_member_id), None)
    if owner is None:
        raise CareNotFoundError
    name = owner.member.name
    care.owners.remove(owner)
    add_event(
        session,
        care,
        CareEventKind.OWNERS,
        {"action": "removed", "memberId": owner_member_id, "name": name},
        user_id=user_id,
        member_id=member_id,
        now=_db_now(session),
    )
    session.commit()


# --- Entries inside a care, links and moving entries in ------------------------------------------


@dataclass(frozen=True)
class EntryInCare:
    """What writing an entry inside a care did besides the entry."""

    entry_id: int
    next_check_in_on: date | None
    check_in_moved: bool
    share_event_id: int | None = None


def create_entry_in_care(
    session: Session,
    viewer: CareLogViewer,
    care_id: int,
    fields: CareLogFields,
    *,
    author_user_id: str,
    author_member_id: int,
    source: SourceInput | None,
    next_check_in_on: date | None,
    today: date,
    share: bool = False,
    share_message: str | None = None,
) -> EntryInCare:
    """Rules 9, 23, 28: an entry inside the care (no visibility of its own, people optional but the care's
    own). Sending `nextCheckInOn` moves the care's check-in and is a manager's (403 `owner`; 422 `check_in`
    on a closed care or a past date). It is an update of the care. The route checked the caller opens the
    care and holds `care: update`. An entry inside a care has no conversation: a `share_message` is
    `InsideCareError` (care-sharing rule 22)."""
    if share_message is not None:
        raise InsideCareError
    care = _lock_care(session, care_id)
    fields = validate_fields(fields, today=today, previous=None, in_care=True)
    if share and fields.status != CareLogStatus.DONE:
        raise CareLogInvalidError("not_done", "Only a done entry can be shared.")
    allowed = care_person_keys(session, care_id)
    if any(person not in allowed for person in fields.people):
        raise CareLogInvalidError("people", "Add them to the care first.")
    check_participants(session, fields.participants)
    moved = False
    if next_check_in_on is not None:
        _require_manager(viewer, care)
        if care.status == CareStatus.CLOSED:
            raise CareLogInvalidError("check_in", "A closed care has no check-in: reopen it first.")
        new_date = _check_in_date(next_check_in_on, today=today)
        moved = new_date != care.next_check_in_on
        care.next_check_in_on = new_date
    entry = build_entry(
        replace(fields, visibility=None),
        author_user_id=author_user_id,
        author_member_id=author_member_id,
        source=source,
    )
    entry.care_case_id = care_id
    session.add(entry)
    session.flush()
    share_event_id: int | None = None
    if share:
        _, share_event_id = add_share(session, entry, user_id=author_user_id, member_id=author_member_id)
    touch(care, user_id=author_user_id, now=_db_now(session))
    entry_id = entry.id
    check_in = care.next_check_in_on
    session.commit()
    return EntryInCare(
        entry_id=entry_id,
        next_check_in_on=check_in,
        check_in_moved=moved,
        share_event_id=share_event_id,
    )


def link_row(care_id: int, source: SourceInput, user_id: str) -> CareCaseLink:
    """A link with the source columns a care log entry's source has."""
    link = CareCaseLink(care_case_id=care_id, source_kind=source.kind, created_by_user_id=user_id)
    if source.kind == CareLogSourceKind.ATTENDANCE and source.person is not None:
        link.source_report_id = source.report_id
        link.source_member_id = source.person[1] if source.person[0] == "member" else None
        link.source_guest_id = source.person[1] if source.person[0] == "guest" else None
    elif source.kind == CareLogSourceKind.SECTION:
        link.source_report_id = source.report_id
        link.source_section = source.section
    else:
        link.source_conversation_id = source.conversation_id
    return link


def _same_source(link: CareCaseLink, source: SourceInput) -> bool:
    if link.source_kind != source.kind:
        return False
    if source.kind == CareLogSourceKind.ATTENDANCE and source.person is not None:
        kind, person_id = source.person
        return link.source_report_id == source.report_id and (
            link.source_member_id == person_id if kind == "member" else link.source_guest_id == person_id
        )
    if source.kind == CareLogSourceKind.SECTION:
        return link.source_report_id == source.report_id and link.source_section == source.section
    return link.source_conversation_id == source.conversation_id


def add_link(session: Session, care_id: int, source: SourceInput, *, user_id: str, member_id: int) -> int:
    """Rules 35, 36: link a report row, section or thread to the care (the route checked the caller sees
    it and opens the care). Not on a closed care; not twice."""
    care = _lock_care(session, care_id)
    if care.status == CareStatus.CLOSED:
        raise CareConflictError("closed", "A closed care takes no new links: reopen it first.")
    if any(_same_source(link, source) for link in care_links(session, care_id)):
        raise CareConflictError("already_linked", "This is already linked to the care.")
    link = link_row(care_id, source, user_id)
    session.add(link)
    session.flush()
    link_id = link.id
    add_event(
        session,
        care,
        CareEventKind.LINKED,
        {"linkId": link_id},
        user_id=user_id,
        member_id=member_id,
        now=_db_now(session),
    )
    session.commit()
    return link_id


def remove_link(
    session: Session,
    viewer: CareLogViewer,
    care_id: int,
    link_id: int,
    *,
    user_id: str,
    member_id: int,
) -> None:
    """A manager unlinks a source; the care keeps what it learned (the link row goes, an event stays)."""
    care = _lock_care(session, care_id)
    _require_manager(viewer, care)
    link = session.scalars(
        select(CareCaseLink).where(CareCaseLink.id == link_id, CareCaseLink.care_case_id == care_id)
    ).one_or_none()
    if link is None:
        raise CareNotFoundError
    session.delete(link)
    add_event(
        session,
        care,
        CareEventKind.UNLINKED,
        {"linkId": link_id, "reason": "removed"},
        user_id=user_id,
        member_id=member_id,
        now=_db_now(session),
    )
    session.commit()


def unlink_report_sources(session: Session, report_id: int, *, user_id: str) -> None:
    """Part 2 decisions 9: a report is about to be deleted. Each link to it (or to one of its threads)
    gets an `unlinked` event in the same transaction; the foreign keys then null its ids."""
    conversations = select(ReportConversation.id).where(ReportConversation.report_id == report_id)
    links = session.scalars(
        select(CareCaseLink).where(
            or_(
                CareCaseLink.source_report_id == report_id,
                CareCaseLink.source_conversation_id.in_(conversations),
            )
        )
    ).all()
    now = _db_now(session)
    for link in links:
        care = session.get(CareCase, link.care_case_id)
        if care is not None:
            add_event(
                session,
                care,
                CareEventKind.UNLINKED,
                {"linkId": link.id, "reason": "reportDeleted"},
                user_id=user_id,
                member_id=None,
                now=now,
            )


def move_entry_in(
    session: Session,
    viewer: CareLogViewer,
    care: CareCase,
    entry_id: int,
    *,
    user_id: str,
    member_id: int,
    now: datetime,
    write_event: bool = True,
) -> None:
    """Rules 34, 35: a care log entry the caller sees moves inside the care. Its author or `careLog: all`
    only (403 `author`); not one already in a care (409 `in_care`); its people must be the care's (422
    `people`). Its own visibility goes (the care's audience decides) and its participants stay."""
    if session.scalar(care_log_entry_visible_query(viewer, entry_id)) is None:
        raise CareNotFoundError
    session.execute(select(CareLogEntry.id).where(CareLogEntry.id == entry_id).with_for_update())
    entry = session.scalars(
        select(CareLogEntry)
        .options(selectinload(CareLogEntry.people))
        .where(CareLogEntry.id == entry_id, CareLogEntry.deleted_at.is_(None))
        .execution_options(populate_existing=True)
    ).one_or_none()
    if entry is None:
        raise CareNotFoundError
    if entry.care_case_id is not None:
        raise CareConflictError("in_care", "This entry is already inside a care.")
    # Care-sharing rule 17: under the entry's lock, which a new thread takes too, so they can't both win.
    if has_conversation(session, entry_id):
        raise CareConflictError("has_conversation", "Entries with a conversation can't be moved into a care.")
    if not (viewer.sees_all or entry.author_user_id == user_id):
        raise CareForbiddenError("author", "Only the entry's author or an elder can move it into a care.")
    allowed = care_person_keys(session, care.id)
    if any(person_key(p.member_id, p.guest_id) not in allowed for p in entry.people):
        raise CareLogInvalidError("people", "Add the people the entry is about to the care first.")
    before = entry.visibility.value if entry.visibility is not None else None
    entry.care_case_id = care.id
    entry.visibility = None
    session.flush()
    if write_event:
        add_event(
            session,
            care,
            CareEventKind.ENTRY_MOVED,
            {"entryId": entry_id, "visibilityBefore": before},
            user_id=user_id,
            member_id=member_id,
            now=now,
        )
    else:
        touch(care, user_id=user_id, now=now)


def add_entry_link(
    session: Session, viewer: CareLogViewer, care_id: int, entry_id: int, *, user_id: str, member_id: int
) -> None:
    """`POST /care-cases/{id}/links` with a care log entry: move it in (not on a closed care)."""
    care = _lock_care(session, care_id)
    if care.status == CareStatus.CLOSED:
        raise CareConflictError("closed", "A closed care takes no new entries moved in: reopen it first.")
    move_entry_in(session, viewer, care, entry_id, user_id=user_id, member_id=member_id, now=_db_now(session))
    session.commit()


# Rule 34: how wide an audience is, to say whether moving an entry in narrows or widens who sees it.
_AUDIENCE_RANK = {"private": 0, "leaders": 1, "peoplesLeaders": 1, "allLeaders": 2}


@dataclass(frozen=True)
class MovePreview:
    entry_id: int
    before: str
    after: CareVisibility
    change: Literal["narrows", "widens", "same"]
    participants: list[tuple[int, str]]


def move_preview(
    session: Session, viewer: CareLogViewer, entry_id: int, after: CareVisibility
) -> MovePreview:
    """What moving the entry under a care with this visibility would change (rule 34). The participants
    keep the entry whatever it says (rule 9)."""
    entry = get_entry(session, entry_id)
    if entry is None or session.scalar(care_log_entry_visible_query(viewer, entry_id)) is None:
        raise CareNotFoundError
    if entry.care_case_id is not None or entry.visibility is None:
        raise CareConflictError("in_care", "This entry is already inside a care.")
    if has_conversation(session, entry_id):
        raise CareConflictError("has_conversation", "Entries with a conversation can't be moved into a care.")
    before = entry.visibility.value
    rank_before = _AUDIENCE_RANK[before]
    rank_after = _AUDIENCE_RANK[after.value]
    change: Literal["narrows", "widens", "same"] = (
        "same" if rank_after == rank_before else "narrows" if rank_after < rank_before else "widens"
    )
    return MovePreview(
        entry_id=entry_id,
        before=before,
        after=after,
        change=change,
        participants=[(p.member_id, p.member.name) for p in entry.participants],
    )


def mark_read(session: Session, care_id: int, user_id: str) -> None:
    """Rule 28: the caller has read up to the care's last activity. Never moved back."""
    last = session.scalar(select(CareCase.last_activity_at).where(CareCase.id == care_id))
    if last is None:
        raise CareNotFoundError
    statement = pg_insert(CareCaseRead).values(care_case_id=care_id, user_id=user_id, last_read_at=last)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[CareCaseRead.church_id, CareCaseRead.care_case_id, CareCaseRead.user_id],
            set_={"last_read_at": func.greatest(CareCaseRead.last_read_at, statement.excluded.last_read_at)},
        )
    )
    session.commit()


def stream_entries(session: Session, viewer: CareLogViewer, care_id: int) -> list[CareLogEntry]:
    """The entries inside the care that the caller sees (the one condition, rule 9), not deleted; the
    caller already opens the care. Cancelled and planned ones stay: the stream is the whole story."""
    ids = session.scalars(
        select(CareLogEntry.id).where(
            CareLogEntry.care_case_id == care_id,
            CareLogEntry.deleted_at.is_(None),
            care_log_visible_condition(viewer),
        )
    )
    return load_entries(session, list(ids))


def deleted_entry_stubs(
    session: Session, viewer: CareLogViewer, care_id: int
) -> list[tuple[int, date, datetime]]:
    """What is left of the entries deleted inside the care that the caller would have seen: (id, date,
    created at), no content, newest first like the stream (decision 13)."""
    rows = session.execute(
        select(CareLogEntry.id, CareLogEntry.occurred_on, CareLogEntry.created_at)
        .where(
            CareLogEntry.care_case_id == care_id,
            CareLogEntry.deleted_at.is_not(None),
            care_log_visible_condition(viewer),
        )
        .order_by(CareLogEntry.created_at.desc(), CareLogEntry.id.desc())
    )
    return [(row.id, row.occurred_on, row.created_at) for row in rows]


def care_events(session: Session, care_id: int) -> list[CareCaseEvent]:
    return list(
        session.scalars(
            select(CareCaseEvent)
            .options(joinedload(CareCaseEvent.by_member))
            .where(CareCaseEvent.care_case_id == care_id)
            .order_by(CareCaseEvent.created_at.desc(), CareCaseEvent.id.desc())
        )
    )


def care_links(session: Session, care_id: int) -> list[CareCaseLink]:
    return list(
        session.scalars(
            select(CareCaseLink).where(CareCaseLink.care_case_id == care_id).order_by(CareCaseLink.id)
        )
    )


def last_read_at(session: Session, care_id: int, user_id: str) -> datetime | None:
    return session.scalar(
        select(CareCaseRead.last_read_at).where(
            CareCaseRead.care_case_id == care_id, CareCaseRead.user_id == user_id
        )
    )


def is_unread(care: CareCase, read_at: datetime | None, user_id: str) -> bool:
    """Rule 28: someone else's update after the caller's read mark (or none yet)."""
    return care.last_activity_by_user_id != user_id and (read_at is None or read_at < care.last_activity_at)
