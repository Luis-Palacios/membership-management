from collections.abc import Collection
from datetime import date, timedelta

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    exists,
    false,
    func,
    literal,
    null,
    or_,
    select,
    true,
)
from sqlalchemy.orm import InstrumentedAttribute

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.models import (
    CareCase,
    CareCaseLink,
    CareCaseOwner,
    CareCasePerson,
    CareLogEntry,
    CareLogEntryParticipant,
    CareLogEntryPerson,
    CareLogKind,
    CareLogSourceKind,
    CareLogStatus,
    CareLogVisibility,
    CareVisibility,
)
from membership_management.data.guests.models import Guest, GuestStatus
from membership_management.data.guests.queries import guest_name_match
from membership_management.data.members.models import Member, MemberStatus
from membership_management.data.members.queries import member_name_match
from membership_management.data.small_groups.models import (
    ReportConversation,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
)
from membership_management.data.small_groups.results import PersonKey


def member_in_scope_condition(
    viewer: CareLogViewer, member_id: InstrumentedAttribute[int | None] | InstrumentedAttribute[int]
) -> ColumnElement[bool]:
    """The member is in the caller's members scope: `members: all`, or active in an open group of the
    scope (`MemberScope`, `api/access.py`)."""
    if viewer.members_full:
        return true()
    if viewer.member_group_ids is not None and not viewer.member_group_ids:
        return false()
    open_groups = select(SmallGroup.id).where(SmallGroup.closed_at.is_(None))
    if viewer.member_group_ids is not None:
        open_groups = open_groups.where(SmallGroup.id.in_(viewer.member_group_ids))
    return exists().where(
        SmallGroupMember.member_id == member_id,
        SmallGroupMember.left_at.is_(None),
        SmallGroupMember.small_group_id.in_(open_groups),
    )


def guest_in_scope_condition(
    viewer: CareLogViewer, guest_id: InstrumentedAttribute[int | None] | InstrumentedAttribute[int]
) -> ColumnElement[bool]:
    """The guest is in the caller's guests scope: `guests: all`, or with an open period in a guest group
    the caller leads (`GuestScope`, `api/access.py`)."""
    if viewer.guests_full:
        return true()
    if not viewer.guest_group_ids:
        return false()
    return exists().where(
        SmallGroupMember.guest_id == guest_id,
        SmallGroupMember.left_at.is_(None),
        SmallGroupMember.small_group_id.in_(viewer.guest_group_ids),
    )


def owned_by_condition(user_id: str) -> ColumnElement[bool]:
    """The user owns the care **through the account link** (rules 18, 21): the owner row's member is linked
    to this user today (`members.user_id`). `care_case_owners.user_id` is an audit copy nobody reads, so an
    unlinked owner opens nothing through ownership and a relinked one does again."""
    return exists().where(
        CareCaseOwner.care_case_id == CareCase.id,
        CareCaseOwner.member_id.in_(select(Member.id).where(Member.user_id == user_id)),
    )


def care_visible_condition(viewer: CareLogViewer) -> ColumnElement[bool]:
    """Rule 18, over `care_cases`: who can open a care. The one definition; every route, list, count, the
    timeline source, the linked lookups and the entries inside a care use it. `care: all` opens every
    care; otherwise `care: view` and one of: an owner; `peoplesLeaders` with a person of the care in the
    caller's members / guests scope; `allLeaders`. For those last two the person never sees it (rule 43,
    as rule 8): a care with the caller's own member among its people is not opened through them. An
    owner is an explicit grant and `care: all` sees everything, as `careLog: all` does."""
    if viewer.care_all:
        return true()
    if not viewer.care_view:
        return false()
    owner = owned_by_condition(viewer.user_id)
    person_in_scope = exists().where(
        CareCasePerson.care_case_id == CareCase.id,
        or_(
            and_(
                CareCasePerson.member_id.is_not(None),
                member_in_scope_condition(viewer, CareCasePerson.member_id),
            ),
            and_(
                CareCasePerson.guest_id.is_not(None),
                guest_in_scope_condition(viewer, CareCasePerson.guest_id),
            ),
        ),
    )
    audience = or_(
        and_(CareCase.visibility == CareVisibility.PEOPLES_LEADERS, person_in_scope),
        CareCase.visibility == CareVisibility.ALL_LEADERS,
    )
    if viewer.member_id is not None:
        about_me = exists().where(
            CareCasePerson.care_case_id == CareCase.id, CareCasePerson.member_id == viewer.member_id
        )
        audience = and_(audience, ~about_me)
    return or_(owner, audience)


def care_can_open_query(viewer: CareLogViewer, care_id: int) -> Select:
    """One row when the care exists and the caller can open it (rule 19: otherwise it isn't there)."""
    return select(CareCase.id).where(CareCase.id == care_id, care_visible_condition(viewer))


def care_log_visible_condition(viewer: CareLogViewer) -> ColumnElement[bool]:
    """Rule 8 with rules 3 and 9, over `care_log_entries` (deleted entries are the caller's to filter).
    An entry outside any care: `careLog: all` sees every entry, the author their own, a participant (the
    viewer's member is in "with whom") the entries they are named on, `leaders` and `private` alike and
    with or without `careLog: view` (the routes ask for that), and `careLog: view` the `leaders` entries
    with at least one of their people in the caller's members or guests scope. Except for `careLog: all`
    and the author, an entry about the viewer's own member is never seen. An entry **inside** a care
    follows the care's audience (rule 18): `care: all`, its author, or (not about the viewer's own
    member) a participant or whoever can open the care; `careLog: all` alone doesn't open it. The one
    definition; lists, the timeline and the single-entry check all use it."""
    in_care = CareLogEntry.care_case_id.is_not(None)
    return or_(
        and_(~in_care, _standalone_entry_visible(viewer)),
        and_(in_care, _in_care_entry_visible(viewer)),
    )


def _in_care_entry_visible(viewer: CareLogViewer) -> ColumnElement[bool]:
    if viewer.care_all:
        return true()
    own = CareLogEntry.author_user_id == viewer.user_id
    opens = exists().where(CareCase.id == CareLogEntry.care_case_id, care_visible_condition(viewer))
    if viewer.member_id is None:
        return or_(own, opens)
    named = exists().where(
        CareLogEntryParticipant.entry_id == CareLogEntry.id,
        CareLogEntryParticipant.member_id == viewer.member_id,
    )
    # About the viewer through the entry's own people or, since people are optional inside a care, the
    # care's (rule 43): being named in "with whom" never opens an entry of a care about yourself.
    about_me = or_(
        exists().where(
            CareLogEntryPerson.entry_id == CareLogEntry.id, CareLogEntryPerson.member_id == viewer.member_id
        ),
        exists().where(
            CareCasePerson.care_case_id == CareLogEntry.care_case_id,
            CareCasePerson.member_id == viewer.member_id,
        ),
    )
    return or_(own, and_(or_(named, opens), ~about_me))


def _standalone_entry_visible(viewer: CareLogViewer) -> ColumnElement[bool]:
    """Rule 8 with rule 3 for an entry outside any care (see `care_log_visible_condition`)."""
    if viewer.sees_all:
        return true()
    own = CareLogEntry.author_user_id == viewer.user_id
    named = false()
    about_me: ColumnElement[bool] | None = None
    if viewer.member_id is not None:
        named = exists().where(
            CareLogEntryParticipant.entry_id == CareLogEntry.id,
            CareLogEntryParticipant.member_id == viewer.member_id,
        )
        about_me = exists().where(
            CareLogEntryPerson.entry_id == CareLogEntry.id, CareLogEntryPerson.member_id == viewer.member_id
        )
    if not viewer.can_view:
        return or_(own, and_(named, ~about_me) if about_me is not None else named)
    person_in_scope = exists().where(
        CareLogEntryPerson.entry_id == CareLogEntry.id,
        or_(
            and_(
                CareLogEntryPerson.member_id.is_not(None),
                member_in_scope_condition(viewer, CareLogEntryPerson.member_id),
            ),
            and_(
                CareLogEntryPerson.guest_id.is_not(None),
                guest_in_scope_condition(viewer, CareLogEntryPerson.guest_id),
            ),
        ),
    )
    leaders_see = and_(CareLogEntry.visibility == CareLogVisibility.LEADERS, person_in_scope)
    visible_to_others = or_(named, leaders_see)
    if about_me is not None:
        # Rule 8: the person themselves never sees it. Without `careLog: all`, an entry about the caller's
        # own member is theirs only as its author (being named in it doesn't lift this).
        visible_to_others = and_(visible_to_others, ~about_me)
    return or_(own, visible_to_others)


def care_log_entry_visible_query(viewer: CareLogViewer, entry_id: int) -> Select:
    """One row when the entry exists, isn't deleted and the caller sees it."""
    return select(CareLogEntry.id).where(
        CareLogEntry.id == entry_id, CareLogEntry.deleted_at.is_(None), care_log_visible_condition(viewer)
    )


def care_people_search_query(viewer: CareLogViewer, text: str, *, limit: int) -> Select:
    """Active members and guests the caller may log care about whose name contains `text` (ignoring case
    and accents). `careLog: all` searches everyone; otherwise the members and guests scopes apply. Ranked:
    names starting with `text`, then the rest, then by name."""
    members = select(
        literal("member").label("kind"),
        Member.id.label("id"),
        Member.name.label("name"),
        null().label("phone"),
        member_name_match(text, prefix=True).label("starts_with"),
    ).where(
        Member.status == MemberStatus.ACTIVE,
        member_name_match(text),
        true() if viewer.sees_all else member_in_scope_condition(viewer, Member.id),
    )
    guests = select(
        literal("guest").label("kind"),
        Guest.id.label("id"),
        Guest.name.label("name"),
        Guest.phone.label("phone"),
        guest_name_match(text, prefix=True).label("starts_with"),
    ).where(
        Guest.status == GuestStatus.ACTIVE,
        guest_name_match(text),
        true() if viewer.sees_all else guest_in_scope_condition(viewer, Guest.id),
    )
    people = members.union_all(guests).subquery()
    return (
        select(people.c.kind, people.c.id, people.c.name, people.c.phone)
        .order_by(people.c.starts_with.desc(), people.c.name, people.c.kind, people.c.id)
        .limit(limit)
    )


def loggable_members_query(viewer: CareLogViewer, member_ids: Collection[int]) -> Select:
    """The ids among `member_ids` of members the caller may log care about (`careLog: all`, or in the
    members scope). Whether they are active is the service's to say, after this."""
    return select(Member.id).where(
        Member.id.in_(member_ids),
        true() if viewer.sees_all else member_in_scope_condition(viewer, Member.id),
    )


def loggable_guests_query(viewer: CareLogViewer, guest_ids: Collection[int]) -> Select:
    """The ids among `guest_ids` of guests the caller may log care about (`careLog: all`, or in the
    guests scope)."""
    return select(Guest.id).where(
        Guest.id.in_(guest_ids),
        true() if viewer.sees_all else guest_in_scope_condition(viewer, Guest.id),
    )


def existing_members_query(member_ids: Collection[int]) -> Select:
    """The ids of the members that exist, for validating participants."""
    return select(Member.id).where(Member.id.in_(member_ids))


def _about_person(person: PersonKey) -> ColumnElement[bool]:
    """The entry is about this member or guest (`care_log_entry_people`)."""
    kind, person_id = person
    column = CareLogEntryPerson.member_id if kind == "member" else CareLogEntryPerson.guest_id
    return exists().where(CareLogEntryPerson.entry_id == CareLogEntry.id, column == person_id)


def _timeline_entries(viewer: CareLogViewer, person: PersonKey) -> tuple[ColumnElement[bool], ...]:
    """What the person timeline lists (rule 13): about the person, the caller sees it, not deleted, not
    cancelled."""
    return (
        CareLogEntry.deleted_at.is_(None),
        CareLogEntry.status != CareLogStatus.CANCELLED,
        _about_person(person),
        care_log_visible_condition(viewer),
    )


def _about_person_in_group(small_group_id: int) -> ColumnElement[bool]:
    """The entry is about at least one member or guest currently in the group (an active membership row)."""
    active = (SmallGroupMember.small_group_id == small_group_id, SmallGroupMember.left_at.is_(None))
    return exists().where(
        CareLogEntryPerson.entry_id == CareLogEntry.id,
        or_(
            CareLogEntryPerson.member_id.in_(select(SmallGroupMember.member_id).where(*active)),
            CareLogEntryPerson.guest_id.in_(select(SmallGroupMember.guest_id).where(*active)),
        ),
    )


def care_log_report_query(viewer: CareLogViewer, report_id: int) -> Select:
    """Rule 70: ids of the entries logged from this report's attendance rows or sections that the caller
    sees, not cancelled or deleted, by date, then time (all-day first), then id."""
    return (
        select(CareLogEntry.id)
        .where(
            CareLogEntry.source_report_id == report_id,
            CareLogEntry.source_kind.in_([CareLogSourceKind.ATTENDANCE, CareLogSourceKind.SECTION]),
            CareLogEntry.deleted_at.is_(None),
            CareLogEntry.status != CareLogStatus.CANCELLED,
            care_log_visible_condition(viewer),
        )
        .order_by(
            CareLogEntry.occurred_on, CareLogEntry.occurred_at_time.asc().nulls_first(), CareLogEntry.id
        )
    )


def care_log_range_query(
    viewer: CareLogViewer,
    *,
    from_: date,
    to: date,
    mine: bool,
    small_group_id: int | None,
    kinds: Collection[CareLogKind],
) -> Select:
    """The calendar's feed (rule 53): ids of the entries the caller sees dated `from_` through `to`, not
    cancelled or deleted (rule 50), by date, then time (all-day first), then id. `mine`: written by the
    caller or naming their member. `small_group_id`: about someone now in that group (the route checks
    the caller's reach). `kinds` empty means every kind."""
    query = (
        select(CareLogEntry.id)
        .where(
            CareLogEntry.deleted_at.is_(None),
            CareLogEntry.status != CareLogStatus.CANCELLED,
            CareLogEntry.occurred_on.between(from_, to),
            care_log_visible_condition(viewer),
        )
        .order_by(
            CareLogEntry.occurred_on, CareLogEntry.occurred_at_time.asc().nulls_first(), CareLogEntry.id
        )
    )
    if mine:
        by_me = CareLogEntry.author_user_id == viewer.user_id
        if viewer.member_id is not None:
            by_me = or_(
                by_me,
                exists().where(
                    CareLogEntryParticipant.entry_id == CareLogEntry.id,
                    CareLogEntryParticipant.member_id == viewer.member_id,
                ),
            )
        query = query.where(by_me)
    if small_group_id is not None:
        query = query.where(_about_person_in_group(small_group_id))
    if kinds:
        query = query.where(CareLogEntry.kind.in_(kinds))
    return query


def person_timeline_care_log_query(
    viewer: CareLogViewer,
    person: PersonKey,
    *,
    today: date,
    from_: date | None,
    to: date | None,
    latest: int | None,
) -> Select:
    """Ids and dates of the entries about the person the caller sees, newest first, between `from_` and
    `to` when given plus every plan still ahead (after `today`) whatever the range, at most `latest`."""
    query = (
        select(CareLogEntry.id.label("id"), CareLogEntry.occurred_on.label("entry_date"))
        .where(*_timeline_entries(viewer, person))
        .order_by(
            CareLogEntry.occurred_on.desc(),
            CareLogEntry.occurred_at_time.desc().nulls_last(),
            CareLogEntry.id.desc(),
        )
        .limit(latest)
    )
    if from_ is not None and to is not None:
        ahead = and_(CareLogEntry.status == CareLogStatus.PLANNED, CareLogEntry.occurred_on > today)
        query = query.where(or_(CareLogEntry.occurred_on.between(from_, to), ahead))
    return query


def person_timeline_care_ids_query(viewer: CareLogViewer, person: PersonKey) -> Select:
    """The cares about the person that the caller can open (rule 38). The dates and the range are the
    service's: they are church dates of `created_at` and `closed_at`."""
    kind, person_id = person
    column = CareCasePerson.member_id if kind == "member" else CareCasePerson.guest_id
    return select(CareCase.id).where(
        care_visible_condition(viewer),
        exists().where(CareCasePerson.care_case_id == CareCase.id, column == person_id),
    )


def linked_cares_query(viewer: CareLogViewer, report_ids: Collection[int]) -> Select:
    """Rule 37: the links of the cares the caller can open to these reports (the row or section of the
    report, or one of its threads): link, care id and title, and the report each is about."""
    report_id = func.coalesce(CareCaseLink.source_report_id, ReportConversation.report_id)
    return (
        select(
            CareCaseLink,
            CareCase.id.label("care_id"),
            CareCase.title.label("care_title"),
            CareCase.status.label("care_status"),
            report_id.label("report_id"),
        )
        .join(CareCase, CareCase.id == CareCaseLink.care_case_id)
        .outerjoin(ReportConversation, ReportConversation.id == CareCaseLink.source_conversation_id)
        .where(report_id.in_(report_ids), care_visible_condition(viewer))
        .order_by(report_id, CareCaseLink.id)
    )


def person_timeline_earliest_care_log_query(viewer: CareLogViewer, person: PersonKey) -> Select:
    """The date of the oldest entry about the person the caller sees, whatever the range."""
    return select(func.min(CareLogEntry.occurred_on)).where(*_timeline_entries(viewer, person))


def coming_up_query(
    viewer: CareLogViewer, member_id: int | None, *, today: date, horizon_days: int
) -> Select:
    """The caller's planned entries (as author or participant, and that they see) not past `horizon_days`
    from today, soonest first (earlier dates, then by time, so past-due plans come first; the service
    splits them with `plan_past_due`)."""
    mine = CareLogEntry.author_user_id == viewer.user_id
    if member_id is not None:
        mine = or_(
            mine,
            exists().where(
                CareLogEntryParticipant.entry_id == CareLogEntry.id,
                CareLogEntryParticipant.member_id == member_id,
            ),
        )
    return (
        select(CareLogEntry.id)
        .where(
            CareLogEntry.deleted_at.is_(None),
            CareLogEntry.status == CareLogStatus.PLANNED,
            CareLogEntry.occurred_on <= today + timedelta(days=horizon_days),
            mine,
            care_log_visible_condition(viewer),
        )
        .order_by(CareLogEntry.occurred_on, CareLogEntry.occurred_at_time.asc().nulls_last(), CareLogEntry.id)
    )


def source_reports_query(report_ids: Collection[int]) -> Select:
    """Report facts a source link shows, by report id."""
    return (
        select(
            SmallGroupReport.id.label("report_id"),
            SmallGroupReport.meeting_date.label("meeting_date"),
            SmallGroup.id.label("group_id"),
            SmallGroup.name.label("group_name"),
            SmallGroup.audience.label("group_audience"),
            SmallGroupReport.status.label("report_status"),
            SmallGroupReport.held.label("held"),
        )
        .join(SmallGroup, SmallGroup.id == SmallGroupReport.small_group_id)
        .where(SmallGroupReport.id.in_(report_ids))
    )


def source_conversations_query(conversation_ids: Collection[int]) -> Select:
    """Report conversations by id, with their report."""
    return select(ReportConversation.id.label("id"), ReportConversation.report_id.label("report_id")).where(
        ReportConversation.id.in_(conversation_ids)
    )
