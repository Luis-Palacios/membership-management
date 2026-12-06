from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time
from typing import TypedDict

from sqlalchemy import Row, Select, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from membership_management.data.care.access_rules import (
    CareLogViewer,
    participant_gains,
    participant_needs_scope,
)
from membership_management.data.care.conversation_services import InsideCareError, write_comment
from membership_management.data.care.errors import CareLogInvalidError, EntryGoneError
from membership_management.data.care.models import (
    PLANNABLE_KINDS,
    CareCase,
    CareCaseLink,
    CareCasePerson,
    CareLogEntry,
    CareLogEntryNote,
    CareLogEntryNoteRevision,
    CareLogEntryParticipant,
    CareLogEntryPerson,
    CareLogEntryRevision,
    CareLogEntryShare,
    CareLogEntryShareRecipient,
    CareLogKind,
    CareLogSourceKind,
    CareLogStatus,
    CareLogVisibility,
    MeetingMode,
)
from membership_management.data.care.queries import (
    care_can_open_query,
    care_log_entry_visible_query,
    care_log_range_query,
    care_log_report_query,
    care_people_search_query,
    coming_up_query,
    existing_members_query,
    loggable_guests_query,
    loggable_members_query,
    source_conversations_query,
    source_reports_query,
)
from membership_management.data.care.results import (
    CareLogFields,
    CarePerson,
    CarePersonRow,
    SourceInput,
    SourceRef,
)
from membership_management.data.care.share_notifications import care_log_shared_event
from membership_management.data.guests.lookup_services import get_led_open_guest_group_ids
from membership_management.data.members.models import Member
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.access_rules import Perms, holds, small_group_scope_for
from membership_management.data.small_groups.models import (
    ConversationSide,
    ReportSection,
    SmallGroupReportAttendance,
)
from membership_management.data.small_groups.queries import people_current_groups_query, people_query
from membership_management.data.small_groups.results import (
    PersonGroup,
    PersonGroupRow,
    PersonKey,
    TaggedPersonRow,
    person_key,
)
from membership_management.data.small_groups.services import (
    TAG_SEARCH_LIMIT,
    TAG_SEARCH_MIN_LENGTH,
    get_led_small_group_ids,
    phone_last4,
)
from membership_management.notifications.entries import mark_subjects_read

# Care spec rules 2, 3 and 4.
MAX_PEOPLE = 10
MAX_PARTICIPANTS = 10
MAX_TEXT = 4000
# The partial unique index of `care_log_entry_notes` (one note per writer, rule 59).
NOTE_UNIQUE_INDEX = "uq_care_log_entry_notes_entry_id_author_member_id"
MAX_SHORT_TEXT = 200
MAX_CANCEL_REASON = 500
# Rule 11: how far ahead *Coming up* looks.
COMING_UP_DAYS = 7
# `GET /care-log` (rule 53): `to - from` at most this many days (63 days with both ends).
MAX_RANGE_DAYS = 62


class PersonNotFoundError(Exception):
    """Someone the entry is about doesn't exist or is outside the caller's scope: a 404, as for other
    scoped lookups."""


class SourceNotFoundError(Exception):
    """The report row, item or thread an entry is logged from doesn't exist."""


class NotPlannedError(Exception):
    """Only a planned entry can be completed or cancelled."""


class NoteNotAllowedError(Exception):
    """The caller isn't one of the entry's author and participants (403 `not_participant`), or isn't the
    note's writer (403 `not_note_writer`): `code` says which."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class NoteExistsError(Exception):
    """The caller already has a note on this entry (rule 59): 409."""


class NoteNotFoundError(Exception):
    """The note doesn't exist on this entry, or was deleted: 404."""


class AlreadySharedError(Exception):
    """The entry has already been shared with the elders (409 `already_shared`)."""


class NotOnEntryError(Exception):
    """Only the entry's author or a participant may share it (403 `not_on_entry`)."""


class CareLogChanges(TypedDict, total=False):
    """What an edit may change (rule 10): only the keys present are touched."""

    kind: CareLogKind
    meeting_mode: MeetingMode | None
    occurred_on: date
    occurred_at_time: time | None
    text: str | None
    heard_from: str | None
    others: str | None
    visibility: CareLogVisibility
    people: list[PersonKey]
    participants: list[int]


def care_person_keys(session: Session, care_id: int) -> set[PersonKey]:
    """The people a care is about."""
    rows = session.execute(
        select(CareCasePerson.member_id, CareCasePerson.guest_id).where(
            CareCasePerson.care_case_id == care_id
        )
    )
    return {person_key(member_id, guest_id) for member_id, guest_id in rows}


def bump_care_activity(session: Session, care_id: int | None, user_id: str | None, now: datetime) -> None:
    """Rule 28: an entry created, completed or cancelled inside a care is an update of the care (never moved
    back). Nothing for an entry outside any care."""
    if care_id is None or user_id is None:
        return
    session.execute(
        update(CareCase)
        .where(CareCase.id == care_id)
        .values(
            last_activity_at=func.greatest(CareCase.last_activity_at, now), last_activity_by_user_id=user_id
        )
    )


def _clean(value: str | None) -> str | None:
    """Trimmed, and None when nothing is left."""
    if value is None:
        return None
    return value.strip() or None


def _db_now(session: Session) -> datetime:
    """The database clock, so the times written here compare on one clock."""
    return session.execute(select(func.clock_timestamp())).scalar_one()


def _entries_query() -> Select[tuple[CareLogEntry]]:
    return select(CareLogEntry).options(
        selectinload(CareLogEntry.people).options(
            joinedload(CareLogEntryPerson.member), joinedload(CareLogEntryPerson.guest)
        ),
        selectinload(CareLogEntry.participants).joinedload(CareLogEntryParticipant.member),
        joinedload(CareLogEntry.author),
    )


def get_entry(session: Session, entry_id: int) -> CareLogEntry | None:
    """The entry unless it was deleted (soft delete, rule 10): with its people, participants and author."""
    return session.scalars(
        _entries_query().where(CareLogEntry.id == entry_id, CareLogEntry.deleted_at.is_(None))
    ).one_or_none()


def load_entries(session: Session, entry_ids: Sequence[int]) -> list[CareLogEntry]:
    """These entries (not deleted) in the order of `entry_ids`."""
    if not entry_ids:
        return []
    rows = session.scalars(
        _entries_query().where(CareLogEntry.id.in_(entry_ids), CareLogEntry.deleted_at.is_(None))
    ).all()
    by_id = {entry.id: entry for entry in rows}
    return [by_id[i] for i in entry_ids if i in by_id]


def _reloaded(session: Session, entry_id: int) -> CareLogEntry:
    """The entry just written, loaded again with its people (a commit expires everything)."""
    entry = get_entry(session, entry_id)
    if entry is None:  # pragma: no cover - just committed
        raise RuntimeError("the entry just written is gone")
    return entry


def entry_visible(session: Session, viewer: CareLogViewer, entry_id: int) -> bool:
    """Rule 8 for one entry, by the same condition the lists use (`care_log_visible_condition`)."""
    return session.scalar(care_log_entry_visible_query(viewer, entry_id)) is not None


def participant_users(session: Session, member_ids: Sequence[int]) -> dict[int, tuple[str, str | None]]:
    """Each member's name and linked auth-server user (None: no user). `participants` 422 for an unknown
    id."""
    members = {
        m.id: (m.name, m.user_id) for m in session.scalars(select(Member).where(Member.id.in_(member_ids)))
    }
    if set(members) != set(member_ids):
        raise CareLogInvalidError("participants", "Someone you added doesn't exist.")
    return members


def participant_viewer(session: Session, perms: Perms, user_id: str, member_id: int) -> CareLogViewer:
    """Another member as a viewer, from their own permissions and the groups they lead today."""
    led = get_led_small_group_ids(session, member_id)
    group_scope = small_group_scope_for(perms, led, member_id)
    return CareLogViewer(
        user_id=user_id,
        sees_all=holds(perms, "careLog", "all"),
        can_view=True,
        members_full=holds(perms, "members", "all"),
        member_group_ids=(
            frozenset() if group_scope is None else None if group_scope.full else group_scope.group_ids
        ),
        guests_full=holds(perms, "guests", "all"),
        guest_group_ids=get_led_open_guest_group_ids(session, member_id),
        member_id=member_id,
        care_all=holds(perms, "care", "all"),
        care_view=holds(perms, "care", "view"),
    )


def participants_gaining_in_care(
    session: Session,
    *,
    care_id: int,
    participants: Sequence[int],
    user_ids: Mapping[int, str | None],
    people: Sequence[PersonKey],
    perms_by_user: Mapping[str, Perms] | None,
    caller_member_id: int | None,
) -> list[int] | None:
    """Rules 3 and 9 for an entry inside a care: a participant gains it when they couldn't open the care
    themselves (rule 18, with their own permissions). Never the caller, one of the entry's or the care's
    people (rule 43: they never see it), nor a member with no user or one auth-server doesn't know. None
    when the permissions couldn't be had."""
    if perms_by_user is None:
        return None
    member_ids = {i for kind, i in people if kind == "member"}
    care_people = session.scalars(
        select(CareCasePerson.member_id).where(CareCasePerson.care_case_id == care_id)
    )
    member_ids.update(i for i in care_people if i is not None)
    gains: list[int] = []
    for member_id in dict.fromkeys(participants):
        user_id = user_ids.get(member_id)
        perms = perms_by_user.get(user_id) if user_id is not None else None
        if perms is None or user_id is None or member_id == caller_member_id or member_id in member_ids:
            continue
        viewer = participant_viewer(session, perms, user_id, member_id)
        if session.scalar(care_can_open_query(viewer, care_id)) is None:
            gains.append(member_id)
    return gains


def participants_gaining(
    session: Session,
    *,
    participants: Sequence[int],
    user_ids: Mapping[int, str | None],
    people: Sequence[PersonKey],
    visibility: CareLogVisibility,
    perms_by_user: Mapping[str, Perms] | None,
    caller_member_id: int | None,
) -> list[int] | None:
    """Rule 3: which participants (member ids, in the order given) gain an entry of the caller's, not yet
    saved, about `people` with this `visibility`, because they wouldn't see it otherwise. It follows rule 8
    with the participant's own permissions (`perms_by_user`, auth-server's answer by user id) and the
    members / guests scope of the groups they lead today. Never the caller's own member, one of the
    people (the person never sees it), nor a member with no user or one auth-server doesn't know (banned,
    unknown): there is no one to show it to. `perms_by_user` None means the permissions couldn't be had:
    None. Scope queries only run for the participants whose answer depends on them."""
    if perms_by_user is None:
        return None
    gains: list[int] = []
    member_ids = [i for kind, i in people if kind == "member"]
    guest_ids = [i for kind, i in people if kind == "guest"]
    for member_id in dict.fromkeys(participants):
        user_id = user_ids.get(member_id)
        perms = perms_by_user.get(user_id) if user_id is not None else None
        if perms is None or member_id == caller_member_id:
            continue
        in_scope = False
        if participant_needs_scope(perms, visibility, is_one_of_the_people=member_id in member_ids):
            viewer = participant_viewer(session, perms, user_id or "", member_id)
            in_scope = bool(
                (
                    member_ids
                    and session.scalars(loggable_members_query(viewer, member_ids)).first() is not None
                )
                or (
                    guest_ids
                    and session.scalars(loggable_guests_query(viewer, guest_ids)).first() is not None
                )
            )
        if participant_gains(
            perms, visibility, is_one_of_the_people=member_id in member_ids, person_in_scope=in_scope
        ):
            gains.append(member_id)
    return gains


def search_people(session: Session, viewer: CareLogViewer, text: str) -> list[CarePerson]:
    """Members and guests the caller may log about matching `text` by name (rule 2), at most
    TAG_SEARCH_LIMIT. Inactive members and guests are never found."""
    text = text.strip()
    if len(text) < TAG_SEARCH_MIN_LENGTH:
        return []
    rows = all_as(session, care_people_search_query(viewer, text, limit=TAG_SEARCH_LIMIT), CarePersonRow)
    if not rows:
        return []
    groups: dict[PersonKey, list[PersonGroup]] = {}
    member_ids = frozenset(r.id for r in rows if r.kind == "member")
    guest_ids = frozenset(r.id for r in rows if r.kind == "guest")
    for g in all_as(session, people_current_groups_query(member_ids, guest_ids), PersonGroupRow):
        groups.setdefault(person_key(g.member_id, g.guest_id), []).append(
            PersonGroup(g.id, g.name, g.audience, g.role)
        )
    return [
        CarePerson(
            person=(row.kind, row.id),
            name=row.name,
            groups=groups.get((row.kind, row.id), []),
            phone_last4=phone_last4(row.phone) if row.kind == "guest" else None,
        )
        for row in rows
    ]


# --- Validation ---------------------------------------------------------------------------------


def validate_fields(
    fields: CareLogFields,
    *,
    today: date,
    previous: CareLogEntry | None,
    allow_past_plan: bool = False,
    in_care: bool = False,
) -> CareLogFields:
    """Rules 1 to 6 for an entry about to be written: returns the fields cleaned (trimmed, people and
    participants without repeats) or raises `CareLogInvalidError`. `previous` is the entry being edited:
    an existing plan may keep a date in the past (it is waiting for *Record how it went*); so may a queued
    one at its report's submit (`allow_past_plan`)."""
    text = _clean(fields.text)
    heard_from = _clean(fields.heard_from)
    others = _clean(fields.others)
    people = list(dict.fromkeys(fields.people))
    participants = list(dict.fromkeys(fields.participants))

    cancelled_ok = previous is not None and previous.status == CareLogStatus.CANCELLED
    if fields.status == CareLogStatus.CANCELLED and not cancelled_ok:
        raise CareLogInvalidError(
            "kind_status", "An entry is created as done or planned; cancel a plan instead."
        )
    # Planned and cancelled entries alike (CHECK ck_care_log_entries_plan_kinds): a cancelled plan's kind
    # can't be edited into one that is never planned.
    if fields.status != CareLogStatus.DONE and fields.kind not in PLANNABLE_KINDS:
        raise CareLogInvalidError("kind_status", "Only a call, message, meeting or visit can be planned.")

    if fields.status == CareLogStatus.DONE and fields.occurred_on > today:
        raise CareLogInvalidError("date", "Something that happened can't be in the future.")
    keeps_date = previous is not None and previous.occurred_on == fields.occurred_on
    if (
        fields.status == CareLogStatus.PLANNED
        and fields.occurred_on < today
        and not keeps_date
        and not allow_past_plan
    ):
        raise CareLogInvalidError("date", "A plan can't be in the past.")

    if fields.status == CareLogStatus.DONE and text is None:
        raise CareLogInvalidError("text", "Write what happened.")
    if text is not None and len(text) > MAX_TEXT:
        raise CareLogInvalidError("text", f"The text can't be longer than {MAX_TEXT} characters.")
    if others is not None and len(others) > MAX_SHORT_TEXT:
        raise CareLogInvalidError("others", f"Others can't be longer than {MAX_SHORT_TEXT} characters.")
    if fields.kind == CareLogKind.HEARD and heard_from is None:
        raise CareLogInvalidError("heard_from", "Say who told us.")
    if heard_from is not None and fields.kind != CareLogKind.HEARD:
        raise CareLogInvalidError("heard_from", "Only something we heard says who told us.")
    if heard_from is not None and len(heard_from) > MAX_SHORT_TEXT:
        raise CareLogInvalidError(
            "heard_from", f"Who told us can't be longer than {MAX_SHORT_TEXT} characters."
        )
    if fields.kind == CareLogKind.MEETING and fields.meeting_mode is None:
        raise CareLogInvalidError("meeting_mode", "Say whether the meeting was in person or online.")
    if fields.kind != CareLogKind.MEETING and fields.meeting_mode is not None:
        raise CareLogInvalidError("meeting_mode", "Only a meeting has a mode.")

    if not people and not in_care:
        raise CareLogInvalidError("people", "Pick at least one person.")
    if len(people) > MAX_PEOPLE:
        raise CareLogInvalidError("people", f"An entry can be about at most {MAX_PEOPLE} people.")
    if len(participants) > MAX_PARTICIPANTS:
        raise CareLogInvalidError(
            "participants", f"At most {MAX_PARTICIPANTS} other staff can be added to an entry."
        )
    return replace(
        fields, text=text, heard_from=heard_from, others=others, people=people, participants=participants
    )


def check_people(session: Session, viewer: CareLogViewer, people: Collection[PersonKey]) -> None:
    """Everyone must be in the caller's scope (`careLog: all` has no limit): `PersonNotFoundError` (404)
    for anyone who isn't, or doesn't exist; then 422 `people` for anyone inactive (rule 2)."""
    member_ids = frozenset(i for kind, i in people if kind == "member")
    guest_ids = frozenset(i for kind, i in people if kind == "guest")
    reachable: set[PersonKey] = set()
    if member_ids:
        reachable |= {("member", i) for i in session.scalars(loggable_members_query(viewer, member_ids))}
    if guest_ids:
        reachable |= {("guest", i) for i in session.scalars(loggable_guests_query(viewer, guest_ids))}
    if any(person not in reachable for person in people):
        raise PersonNotFoundError
    rows = all_as(session, people_query(member_ids, guest_ids), TaggedPersonRow)
    if any(row.inactive for row in rows):
        raise CareLogInvalidError("people", "An inactive member or guest can't be added to a care log entry.")


def check_participants(session: Session, participants: Collection[int]) -> None:
    if not participants:
        return
    found = set(session.scalars(existing_members_query(participants)))
    if found != set(participants):
        raise CareLogInvalidError("participants", "Someone you added doesn't exist.")


# --- Sources ------------------------------------------------------------------------------------


def _source_ref(
    kind: CareLogSourceKind,
    report: Row | None,
    *,
    observation: bool,
    section: ReportSection | None = None,
) -> SourceRef:
    """A SourceRef for a row of `source_reports_query` (None: the source is gone)."""
    if report is None:
        return SourceRef(kind, False, None, None, None, None, None, None, observation, section)
    return SourceRef(
        kind,
        True,
        report.report_id,
        report.meeting_date,
        report.group_id,
        report.group_name,
        report.group_audience,
        report.report_status,
        observation,
        section,
        report.held,
    )


def resolve_source(session: Session, source: SourceInput) -> SourceRef:
    """What the caller names as the source, if it exists (`SourceNotFoundError` otherwise). Whether the
    caller may see it is the API's to say (it knows the observation audience)."""
    if source.kind == CareLogSourceKind.ATTENDANCE:
        if source.report_id is None or source.person is None:
            raise SourceNotFoundError
        kind, person_id = source.person
        on_list = session.scalar(
            select(SmallGroupReportAttendance.id).where(
                SmallGroupReportAttendance.report_id == source.report_id,
                (
                    SmallGroupReportAttendance.member_id
                    if kind == "member"
                    else SmallGroupReportAttendance.guest_id
                )
                == person_id,
            )
        )
        if on_list is None:
            raise SourceNotFoundError
        report = session.execute(source_reports_query([source.report_id])).one_or_none()
        return _source_ref(CareLogSourceKind.ATTENDANCE, report, observation=True)
    if source.kind == CareLogSourceKind.SECTION:
        if source.report_id is None or source.section is None:
            raise SourceNotFoundError
        report = session.execute(source_reports_query([source.report_id])).one_or_none()
        if report is None:
            raise SourceNotFoundError
        return _source_ref(
            CareLogSourceKind.SECTION,
            report,
            observation=source.section == ReportSection.FOLLOW_UP,
            section=source.section,
        )
    if source.conversation_id is None:
        raise SourceNotFoundError
    conversation = session.execute(source_conversations_query([source.conversation_id])).one_or_none()
    if conversation is None:
        raise SourceNotFoundError
    report = session.execute(source_reports_query([conversation.report_id])).one_or_none()
    return _source_ref(CareLogSourceKind.CONVERSATION, report, observation=True)


def source_refs(session: Session, entries: Sequence[CareLogEntry | CareCaseLink]) -> dict[int, SourceRef]:
    """The source of each entry (or care link: the same source columns) that has one, by its id: two
    queries at most. A source that was deleted (its ids went null) is `exists=False`."""
    wanted = [e for e in entries if e.source_kind is not None]
    if not wanted:
        return {}
    conversation_ids = {e.source_conversation_id for e in wanted if e.source_conversation_id is not None}
    conversations = (
        {c.id: c for c in session.execute(source_conversations_query(conversation_ids))}
        if conversation_ids
        else {}
    )
    report_ids = {e.source_report_id for e in wanted if e.source_report_id is not None}
    report_ids |= {c.report_id for c in conversations.values()}
    reports = (
        {r.report_id: r for r in session.execute(source_reports_query(report_ids))} if report_ids else {}
    )
    refs: dict[int, SourceRef] = {}
    for entry in wanted:
        kind = entry.source_kind
        if kind is None:
            continue
        if kind == CareLogSourceKind.ATTENDANCE:
            refs[entry.id] = _source_ref(kind, reports.get(entry.source_report_id or 0), observation=True)
        elif kind == CareLogSourceKind.SECTION:
            refs[entry.id] = _source_ref(
                kind,
                reports.get(entry.source_report_id or 0),
                observation=entry.source_section == ReportSection.FOLLOW_UP,
                section=entry.source_section,
            )
        else:
            conversation = conversations.get(entry.source_conversation_id or 0)
            refs[entry.id] = _source_ref(
                kind,
                reports.get(conversation.report_id) if conversation is not None else None,
                observation=True,
            )
    return refs


def _apply_source(entry: CareLogEntry, source: SourceInput) -> None:
    entry.source_kind = source.kind
    if source.kind == CareLogSourceKind.ATTENDANCE and source.person is not None:
        entry.source_report_id = source.report_id
        entry.source_member_id = source.person[1] if source.person[0] == "member" else None
        entry.source_guest_id = source.person[1] if source.person[0] == "guest" else None
    elif source.kind == CareLogSourceKind.SECTION:
        entry.source_report_id = source.report_id
        entry.source_section = source.section
    else:
        entry.source_conversation_id = source.conversation_id


# --- Writes -------------------------------------------------------------------------------------


def _person_rows(people: Collection[PersonKey]) -> list[CareLogEntryPerson]:
    return [
        CareLogEntryPerson(
            member_id=person_id if kind == "member" else None,
            guest_id=person_id if kind == "guest" else None,
        )
        for kind, person_id in people
    ]


def create_entry(
    session: Session,
    viewer: CareLogViewer,
    fields: CareLogFields,
    *,
    author_user_id: str,
    author_member_id: int,
    source: SourceInput | None,
    today: date,
    share: bool = False,
    share_message: str | None = None,
    share_side: ConversationSide = "leaders",
) -> tuple[CareLogEntry, int | None, int | None]:
    """Rules 1 to 7 and 12: validates, checks the people are in the caller's scope and writes the entry
    with its people and participants. When `share` is true, shares it in the same transaction, with
    `share_message` as the thread's first comment (rule 22). Returns the entry and the share's and the
    comment's event ids (for the fast path)."""
    fields = validate_fields(fields, today=today, previous=None)
    if share and fields.status != CareLogStatus.DONE:
        raise CareLogInvalidError("not_done", "Only a done entry can be shared.")
    check_people(session, viewer, fields.people)
    check_participants(session, fields.participants)
    entry = build_entry(
        fields, author_user_id=author_user_id, author_member_id=author_member_id, source=source
    )
    session.add(entry)
    event_id: int | None = None
    comment_event_id: int | None = None
    if share:
        session.flush()
        event_id, comment_event_id = add_share_with_message(
            session,
            entry,
            user_id=author_user_id,
            member_id=author_member_id,
            message=share_message,
            side=share_side,
        )
    session.commit()
    return _reloaded(session, entry.id), event_id, comment_event_id


def build_entry(
    fields: CareLogFields, *, author_user_id: str, author_member_id: int, source: SourceInput | None
) -> CareLogEntry:
    """The entry for already validated `fields`, not added to any session (`create_entry` commits it;
    the submit of a report with queued entries adds many in its own transaction)."""
    entry = CareLogEntry(
        kind=fields.kind,
        status=fields.status,
        meeting_mode=fields.meeting_mode,
        occurred_on=fields.occurred_on,
        occurred_at_time=fields.occurred_at_time,
        text=fields.text,
        heard_from=fields.heard_from,
        others=fields.others,
        visibility=fields.visibility,
        author_user_id=author_user_id,
        author_member_id=author_member_id,
        people=_person_rows(fields.people),
        participants=[CareLogEntryParticipant(member_id=m) for m in fields.participants],
    )
    if source is not None:
        _apply_source(entry, source)
    return entry


def fields_of(entry: CareLogEntry) -> CareLogFields:
    return CareLogFields(
        kind=entry.kind,
        status=entry.status,
        meeting_mode=entry.meeting_mode,
        occurred_on=entry.occurred_on,
        occurred_at_time=entry.occurred_at_time,
        text=entry.text,
        heard_from=entry.heard_from,
        others=entry.others,
        visibility=entry.visibility,
        people=[person_key(p.member_id, p.guest_id) for p in entry.people],
        participants=[p.member_id for p in entry.participants],
    )


def update_entry(
    session: Session,
    viewer: CareLogViewer,
    entry: CareLogEntry,
    changes: CareLogChanges,
    *,
    today: date,
) -> CareLogEntry:
    """Rule 10: the author edits any field but the status, any time. A changed text keeps the old one in
    `care_log_entry_revisions` (never returned). Only people added now are checked against the scope. The
    row is locked first and the rules run against what it holds then, so an edit can't overwrite the
    outcome of a concurrent complete or write a revision of the wrong text."""
    _lock_entry(session, entry)
    in_care = entry.care_case_id is not None
    if in_care and "visibility" in changes:
        raise CareLogInvalidError("visibility", "An entry inside a care follows the care's audience.")
    current = fields_of(entry)
    merged = replace(current, **changes)
    merged = validate_fields(merged, today=today, previous=entry, in_care=in_care)
    added = [p for p in merged.people if p not in current.people]
    if entry.care_case_id is not None:
        # The care's audience decides, not the person's scope: only the care's own people can be named.
        if any(p not in care_person_keys(session, entry.care_case_id) for p in added):
            raise CareLogInvalidError("people", "Add them to the care first.")
    else:
        check_people(session, viewer, added)
    check_participants(session, [m for m in merged.participants if m not in current.participants])
    if merged == current:
        return entry
    now = _db_now(session)
    if merged.text != current.text:
        entry.revisions.append(CareLogEntryRevision(text=current.text, created_at=now))
    entry.kind = merged.kind
    entry.meeting_mode = merged.meeting_mode
    entry.occurred_on = merged.occurred_on
    entry.occurred_at_time = merged.occurred_at_time
    entry.text = merged.text
    entry.heard_from = merged.heard_from
    entry.others = merged.others
    entry.visibility = merged.visibility
    if merged.people != current.people:
        for row in list(entry.people):
            if person_key(row.member_id, row.guest_id) not in merged.people:
                entry.people.remove(row)
        entry.people.extend(_person_rows(added))
    if merged.participants != current.participants:
        for participant in list(entry.participants):
            if participant.member_id not in merged.participants:
                entry.participants.remove(participant)
        entry.participants.extend(
            CareLogEntryParticipant(member_id=m) for m in merged.participants if m not in current.participants
        )
    entry.edited_at = now
    session.commit()
    return _reloaded(session, entry.id)


def delete_entry(session: Session, entry: CareLogEntry) -> None:
    """Soft delete (rule 10): the row and its texts stay, the API never returns them again."""
    entry.deleted_at = _db_now(session)
    session.commit()


def _lock_entry(session: Session, entry: CareLogEntry) -> None:
    """Lock the entry's row (if it isn't deleted) and read it again, so whatever is decided next sees what
    a concurrent write left. `EntryGoneError` (404) when it was deleted meanwhile."""
    _lock_live_entry(session, entry.id)
    session.refresh(entry)
    # `refresh` reads the columns again; the collections loaded before the lock could be stale (a
    # concurrent edit changing who takes part), so they load again on next use, under the lock.
    session.expire(entry, ["people", "participants"])


def _lock_live_entry(session: Session, entry_id: int) -> None:
    """Lock the entry's row, or `EntryGoneError` (404) when it was deleted meanwhile: a note is written
    only while its entry is there. Taken before the note's lock, in the same order as `add_note`."""
    locked = session.scalar(
        select(CareLogEntry.id)
        .where(CareLogEntry.id == entry_id, CareLogEntry.deleted_at.is_(None))
        .with_for_update()
    )
    if locked is None:
        raise EntryGoneError


def _lock_planned(session: Session, entry: CareLogEntry) -> None:
    """Lock the entry and require it is still planned: a complete and a cancel (or two completes) racing
    each other can't both win, and no outcome is lost."""
    _lock_entry(session, entry)
    if entry.status != CareLogStatus.PLANNED:
        raise NotPlannedError


def complete_entry(
    session: Session,
    entry: CareLogEntry,
    *,
    text: str | None,
    occurred_on: date | None,
    today: date,
    user_id: str | None = None,
    share_by: tuple[str, int] | None = None,
    share_message: str | None = None,
    share_side: ConversationSide = "leaders",
) -> tuple[CareLogEntry, int | None, int | None]:
    """Rule 6: a planned entry becomes done with the outcome text (required) and the actual date
    (default: the planned one), never in the future. The purpose it had is kept as a revision. When
    `share_by` is `(user_id, member_id)`, shares the completed entry in the same transaction, with
    `share_message` as the thread's first comment (rule 22; `InsideCareError` for an entry in a care).
    Returns the entry and the share's and the comment's event ids."""
    _lock_planned(session, entry)
    outcome = _clean(text)
    if outcome is None:
        raise CareLogInvalidError("text", "Write what happened.")
    if len(outcome) > MAX_TEXT:
        raise CareLogInvalidError("text", f"The text can't be longer than {MAX_TEXT} characters.")
    day = occurred_on if occurred_on is not None else entry.occurred_on
    if day > today:
        raise CareLogInvalidError("date", "Something that happened can't be in the future.")
    now = _db_now(session)
    if entry.text is not None:
        entry.revisions.append(CareLogEntryRevision(text=entry.text, created_at=now))
    entry.text = outcome
    entry.occurred_on = day
    entry.status = CareLogStatus.DONE
    entry.completed_at = now
    bump_care_activity(session, entry.care_case_id, user_id, now)
    event_id: int | None = None
    comment_event_id: int | None = None
    if share_by is not None:
        event_id, comment_event_id = add_share_with_message(
            session,
            entry,
            user_id=share_by[0],
            member_id=share_by[1],
            message=share_message,
            side=share_side,
        )
    session.commit()
    return _reloaded(session, entry.id), event_id, comment_event_id


def cancel_entry(
    session: Session, entry: CareLogEntry, *, reason: str | None, user_id: str | None = None
) -> CareLogEntry:
    """Rule 6: a planned entry stays visible as cancelled, with an optional reason."""
    _lock_planned(session, entry)
    cleaned = _clean(reason)
    if cleaned is not None and len(cleaned) > MAX_CANCEL_REASON:
        raise CareLogInvalidError(
            "reason", f"The reason can't be longer than {MAX_CANCEL_REASON} characters."
        )
    entry.status = CareLogStatus.CANCELLED
    entry.cancel_reason = cleaned
    bump_care_activity(session, entry.care_case_id, user_id, _db_now(session))
    session.commit()
    return _reloaded(session, entry.id)


def notes_for_entries(session: Session, entry_ids: Sequence[int]) -> dict[int, list[CareLogEntryNote]]:
    """The notes not deleted of these entries (one query), each list oldest first. The caller has already
    decided who sees the entries: notes are seen by exactly those (rule 60)."""
    notes: dict[int, list[CareLogEntryNote]] = {}
    if not entry_ids:
        return notes
    rows = session.scalars(
        select(CareLogEntryNote)
        .options(joinedload(CareLogEntryNote.author))
        .where(CareLogEntryNote.entry_id.in_(entry_ids), CareLogEntryNote.deleted_at.is_(None))
        .order_by(CareLogEntryNote.created_at, CareLogEntryNote.id)
    )
    for note in rows:
        notes.setdefault(note.entry_id, []).append(note)
    return notes


def can_add_note(
    entry: CareLogEntry,
    notes: Sequence[CareLogEntryNote],
    *,
    user_id: str,
    member_id: int | None,
    can_write: bool,
) -> bool:
    """Rule 59: a done entry with participants; its author or a participant; one note each. Writing needs
    `careLog: create` and a linked member."""
    return (
        can_write
        and member_id is not None
        and entry.status == CareLogStatus.DONE
        and bool(entry.participants)
        and (entry.author_user_id == user_id or is_participant(entry, member_id))
        and all(note.author_member_id != member_id for note in notes)
    )


def _clean_note(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise CareLogInvalidError("text", "Write your note.")
    if len(cleaned) > MAX_TEXT:
        raise CareLogInvalidError("text", f"The note can't be longer than {MAX_TEXT} characters.")
    return cleaned


def add_note(
    session: Session, entry: CareLogEntry, *, user_id: str, member_id: int, text: str
) -> CareLogEntry:
    """Rules 59 and 63: the author or a participant of a done entry with participants writes their own
    note, one each. The entry row is locked first, so what is checked is what is there, and nothing of the
    entry changes (no `edited_at`, no date, no status)."""
    _lock_entry(session, entry)
    if entry.author_user_id != user_id and not is_participant(entry, member_id):
        raise NoteNotAllowedError("not_participant")
    if entry.status != CareLogStatus.DONE:
        raise CareLogInvalidError("not_done", "Only an entry that already happened takes notes.")
    if not entry.participants:
        raise CareLogInvalidError("no_participants", "An entry with nobody taking part has no notes.")
    mine = session.scalar(
        select(CareLogEntryNote.id).where(
            CareLogEntryNote.entry_id == entry.id,
            CareLogEntryNote.author_member_id == member_id,
            CareLogEntryNote.deleted_at.is_(None),
        )
    )
    if mine is not None:
        raise NoteExistsError
    cleaned = _clean_note(text)
    session.add(
        CareLogEntryNote(entry_id=entry.id, author_user_id=user_id, author_member_id=member_id, text=cleaned)
    )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        # Only the partial unique index means "a concurrent note by the same writer"; anything else is a bug.
        diag = getattr(exc.orig, "diag", None)  # psycopg's error details
        if getattr(diag, "constraint_name", None) == NOTE_UNIQUE_INDEX:
            raise NoteExistsError from exc
        raise
    return _reloaded(session, entry.id)


def _locked_note(session: Session, entry_id: int, note_id: int, user_id: str) -> CareLogEntryNote:
    """The note (not deleted, of this entry), row-locked, when `user_id` wrote it (rule 61: nobody else
    edits or deletes it, the entry's author included)."""
    note = session.scalars(
        select(CareLogEntryNote)
        .where(
            CareLogEntryNote.id == note_id,
            CareLogEntryNote.entry_id == entry_id,
            CareLogEntryNote.deleted_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if note is None:
        raise NoteNotFoundError
    if note.author_user_id != user_id:
        raise NoteNotAllowedError("not_note_writer")
    return note


def edit_note(session: Session, entry_id: int, note_id: int, *, user_id: str, text: str) -> CareLogEntry:
    """Rule 61: the writer edits their note any time; the old text goes to a revision (never returned) and
    `edited_at` is set. The same text changes nothing. Nothing is written once the entry is deleted."""
    _lock_live_entry(session, entry_id)
    note = _locked_note(session, entry_id, note_id, user_id)
    cleaned = _clean_note(text)
    if cleaned != note.text:
        now = _db_now(session)
        note.revisions.append(CareLogEntryNoteRevision(text=note.text, created_at=now))
        note.text = cleaned
        note.edited_at = now
        session.commit()
    else:
        session.rollback()  # release the row lock
    return _reloaded(session, entry_id)


def delete_note(session: Session, entry_id: int, note_id: int, *, user_id: str) -> None:
    """Rule 61: soft delete, the note just disappears; its writer can write a new one."""
    _lock_live_entry(session, entry_id)
    note = _locked_note(session, entry_id, note_id, user_id)
    note.deleted_at = _db_now(session)
    session.commit()


def plan_past_due(occurred_on: date, occurred_at_time: time | None, now: datetime) -> bool:
    """Rule 6: a plan waits for *Record how it went* once its moment has passed, in church time. With a
    time, that's when the time passes (a 3 PM call is past due at 3 PM that day); without one, the day
    after its date. `now` is the church's wall-clock time (`church_now()`)."""
    if occurred_on != now.date():
        return occurred_on < now.date()
    return occurred_at_time is not None and occurred_at_time <= now.time()


def is_participant(entry: CareLogEntry, member_id: int | None) -> bool:
    return member_id is not None and any(p.member_id == member_id for p in entry.participants)


def coming_up(
    session: Session, viewer: CareLogViewer, member_id: int | None, *, now: datetime
) -> tuple[list[CareLogEntry], list[CareLogEntry]]:
    """Rule 11: the caller's planned entries (author or participant) not deleted: (past due by
    `plan_past_due`, oldest first; the rest through the next COMING_UP_DAYS days, soonest first)."""
    query = coming_up_query(viewer, member_id, today=now.date(), horizon_days=COMING_UP_DAYS)
    entries = load_entries(session, list(session.scalars(query)))
    past_due = [e for e in entries if plan_past_due(e.occurred_on, e.occurred_at_time, now)]
    due_ids = {e.id for e in past_due}

    return past_due, [e for e in entries if e.id not in due_ids]


def entries_of_report(session: Session, viewer: CareLogViewer, report_id: int) -> list[CareLogEntry]:
    """Rule 70: the entries that came from this report, as far as the caller sees them. No paging: a
    report has few."""
    return load_entries(session, list(session.scalars(care_log_report_query(viewer, report_id))))


def entries_in_range(
    session: Session,
    viewer: CareLogViewer,
    *,
    from_: date,
    to: date,
    mine: bool,
    small_group_id: int | None,
    kinds: Collection[CareLogKind],
) -> list[CareLogEntry]:
    """Rule 53: the entries the caller sees from `from_` through `to` (both included), by date and time.
    422 `range` when `to` is before `from_` or they are more than `MAX_RANGE_DAYS` days apart. The caller's
    reach to `small_group_id` is the route's to check."""
    if to < from_:
        raise CareLogInvalidError("range", "The range must start on or before its end.")
    if (to - from_).days > MAX_RANGE_DAYS:
        raise CareLogInvalidError("range", f"The range can't be longer than {MAX_RANGE_DAYS + 1} days.")
    query = care_log_range_query(
        viewer, from_=from_, to=to, mine=mine, small_group_id=small_group_id, kinds=kinds
    )
    return load_entries(session, list(session.scalars(query)))


# --- Sharing (care-sharing spec, Part 1) ---------------------------------------------------------


def add_share(
    session: Session, entry: CareLogEntry, *, user_id: str, member_id: int
) -> tuple[CareLogEntryShare, int]:
    """Create the share row and its `care_log_entry.shared` outbox event in the caller's transaction
    (flushes, never commits). Caller must have already checked status == DONE and uniqueness."""
    share = CareLogEntryShare(
        care_log_entry_id=entry.id, shared_by_user_id=user_id, shared_by_member_id=member_id
    )
    session.add(share)
    session.flush()
    event = care_log_shared_event(share, share.created_at)
    session.add(event)
    session.flush()
    return share, event.id


def add_share_with_message(
    session: Session,
    entry: CareLogEntry,
    *,
    user_id: str,
    member_id: int,
    message: str | None,
    side: ConversationSide,
) -> tuple[int, int | None]:
    """`add_share`, plus the message as the thread's first comment, written exactly as `POST /share` does
    (care-sharing rule 22), in the caller's transaction (never commits). The entry must be done and
    flushed. An entry inside a care has no thread: `InsideCareError` for a message. Returns the share's
    event id and the comment's (None without a message or while comment notifications are off)."""
    if message is not None and entry.care_case_id is not None:
        raise InsideCareError
    _, event_id = add_share(session, entry, user_id=user_id, member_id=member_id)
    comment_event_id: int | None = None
    if message is not None:
        _, comment_event_id = write_comment(
            session,
            entry.id,
            user_id=user_id,
            author_member_id=member_id,
            side=side,
            body=message,
            from_share=True,
        )
    return event_id, comment_event_id


def share_entry(
    session: Session,
    entry: CareLogEntry,
    *,
    user_id: str,
    member_id: int,
    message: str | None = None,
    side: ConversationSide = "leaders",
) -> tuple[CareLogEntryShare, int, int | None]:
    """Rules 1-3: lock the entry, verify the caller is its author or a participant, that it is done,
    and that it hasn't been shared yet, then write the share + outbox event and commit. With a `message`
    (care-sharing rule 22) the thread's first comment is written in the same transaction, on `side`
    (an entry inside a care has no thread: `InsideCareError`). Returns the share, its event's id and the
    comment's event id (None when comment notifications are off or there is no message)."""
    _lock_entry(session, entry)
    if entry.author_user_id != user_id and not is_participant(entry, member_id):
        raise NotOnEntryError
    if entry.status != CareLogStatus.DONE:
        raise CareLogInvalidError("not_done", "Only a done entry can be shared.")
    if (
        session.scalar(select(CareLogEntryShare.id).where(CareLogEntryShare.care_log_entry_id == entry.id))
        is not None
    ):
        raise AlreadySharedError
    if message is not None and entry.care_case_id is not None:
        raise InsideCareError
    share, event_id = add_share(session, entry, user_id=user_id, member_id=member_id)
    comment_event_id: int | None = None
    if message is not None:
        _, comment_event_id = write_comment(
            session,
            entry.id,
            user_id=user_id,
            author_member_id=member_id,
            side=side,
            body=message,
            from_share=True,
        )
    session.commit()
    return (
        session.scalars(
            select(CareLogEntryShare)
            .where(CareLogEntryShare.id == share.id)
            .options(
                joinedload(CareLogEntryShare.shared_by),
                selectinload(CareLogEntryShare.recipients).selectinload(CareLogEntryShareRecipient.member),
            )
        ).one(),
        event_id,
        comment_event_id,
    )


def shares_for_entries(session: Session, entry_ids: Sequence[int]) -> dict[int, CareLogEntryShare]:
    """Load shares (with sharer and recipients) for the given entry ids in one query."""
    if not entry_ids:
        return {}
    rows = session.scalars(
        select(CareLogEntryShare)
        .where(CareLogEntryShare.care_log_entry_id.in_(entry_ids))
        .options(
            joinedload(CareLogEntryShare.shared_by),
            selectinload(CareLogEntryShare.recipients).selectinload(CareLogEntryShareRecipient.member),
        )
    ).all()
    return {share.care_log_entry_id: share for share in rows}


def mark_share_seen(session: Session, entry_id: int, user_id: str) -> None:
    """Rule 11: set `seen_at` once if the caller is a recipient with none yet, and mark any in-app
    notification for `care_log_share:{entry_id}` read. No-op when not a recipient."""
    share_id_subq = (
        select(CareLogEntryShare.id).where(CareLogEntryShare.care_log_entry_id == entry_id).scalar_subquery()
    )
    session.execute(
        update(CareLogEntryShareRecipient)
        .where(
            CareLogEntryShareRecipient.share_id == share_id_subq,
            CareLogEntryShareRecipient.user_id == user_id,
            CareLogEntryShareRecipient.seen_at.is_(None),
        )
        .values(seen_at=func.now())
    )
    mark_subjects_read(session, user_id, [f"care_log_share:{entry_id}"])
    session.commit()
