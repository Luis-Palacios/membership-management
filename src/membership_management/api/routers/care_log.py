import logging
from datetime import date
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status

from membership_management.api.access import comment_side
from membership_management.api.care_access import CareContext, CareContextDep
from membership_management.api.care_log import (
    ensure_sharing_enabled,
    entry_schemas,
    meeting_mode_from_api,
    share_schema,
    source_input,
    source_visible,
)
from membership_management.api.church_time import church_now, church_today
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, has_permission, require_permission
from membership_management.api.rate_limit import default_user_rate_limit
from membership_management.api.schemas.care_log import (
    CareAudienceBodySchema,
    CareAudienceGainSchema,
    CareAudienceSchema,
    CareLogCancelSchema,
    CareLogComingUpSchema,
    CareLogCompleteSchema,
    CareLogCreatedSchema,
    CareLogCreateSchema,
    CareLogEntrySchema,
    CareLogNoteBodySchema,
    CareLogShareBodySchema,
    CareLogShareSchema,
    CareLogUpdateSchema,
    CarePersonRefSchema,
    CarePersonSearchRowSchema,
)
from membership_management.api.schemas.person import PersonSchema
from membership_management.api.schemas.small_group_reports import TagSearchGroupSchema
from membership_management.api.tenant import get_church_context
from membership_management.data.care.case_services import (
    CareConflictError,
    CareForbiddenError,
    CareNotFoundError,
    care_can_open,
    create_entry_in_care,
)
from membership_management.data.care.conversation_services import InsideCareError
from membership_management.data.care.models import (
    CareLogEntry,
    CareLogKind,
    CareLogSourceKind,
    CareLogVisibility,
)
from membership_management.data.care.results import CareLogFields
from membership_management.data.care.services import (
    MAX_PARTICIPANTS,
    MAX_PEOPLE,
    AlreadySharedError,
    CareLogChanges,
    CareLogInvalidError,
    EntryGoneError,
    NoteExistsError,
    NoteNotAllowedError,
    NoteNotFoundError,
    NotOnEntryError,
    NotPlannedError,
    PersonNotFoundError,
    SourceNotFoundError,
    add_note,
    cancel_entry,
    check_people,
    coming_up,
    complete_entry,
    create_entry,
    delete_entry,
    delete_note,
    edit_note,
    entries_in_range,
    entry_visible,
    get_entry,
    is_participant,
    mark_share_seen,
    participant_users,
    participants_gaining,
    participants_gaining_in_care,
    resolve_source,
    search_people,
    share_entry,
    update_entry,
)
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import SmallGroup
from membership_management.data.small_groups.results import PersonKey
from membership_management.data.tenancy import current_church
from membership_management.notifications.auth_server import AuthServerUnavailable, permissions_for
from membership_management.worker.fast_path import run_fast_path

# Everyone with a `careLog` permission gets in; the permission of each route and `care_log_visible_condition`
# (rule 8) decide what they see. Outside what they see, every route answers 404.
router = APIRouter(
    prefix="/care-log",
    tags=["care-log"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)

_can_create = Depends(require_permission("careLog", "create"))
_can_view = Depends(require_permission("careLog", "view"))

if TYPE_CHECKING:
    from membership_management.data.small_groups.access_rules import Perms

logger = logging.getLogger(__name__)

_NOT_FOUND = "Care log entry not found."


def _linked_member(member: Member | None) -> Member:
    """Rule 7: logging needs a linked member (reading doesn't)."""
    if member is None:
        raise CodedHTTPError(409, "Link your account to a member to log care.", "link")
    return member


def _share_message(share_with_elders: bool, message: str | None) -> str | None:
    """Care-sharing rule 22 on the checkbox paths: the message (trimmed by the schema; nothing left is
    none), only with `shareWithElders` (else 422 `share_message`)."""
    cleaned = message or None
    if cleaned is not None and not share_with_elders:
        raise CodedHTTPError(422, "A message goes with sharing: send `shareWithElders` too.", "share_message")
    return cleaned


def _http_error(exc: Exception) -> HTTPException:
    """Map a care log domain error to its HTTP error."""
    if isinstance(exc, CareLogInvalidError):
        return CodedHTTPError(422, exc.message, exc.code)
    if isinstance(exc, PersonNotFoundError):
        return HTTPException(status_code=404, detail="Person not found.")
    if isinstance(exc, CareForbiddenError):
        return CodedHTTPError(403, exc.message, exc.code)
    if isinstance(exc, CareConflictError):
        return CodedHTTPError(409, exc.message, exc.code)
    if isinstance(exc, CareNotFoundError):
        return HTTPException(status_code=404, detail="Care not found.")
    if isinstance(exc, SourceNotFoundError):
        return HTTPException(status_code=404, detail="Source not found.")
    if isinstance(exc, NotPlannedError):
        return CodedHTTPError(409, "Only a planned entry can be completed or cancelled.", "not_planned")
    if isinstance(exc, EntryGoneError):
        return HTTPException(status_code=404, detail=_NOT_FOUND)
    if isinstance(exc, NoteNotAllowedError):
        detail = (
            "Only the author or someone who took part can write a note."
            if exc.code == "not_participant"
            else "Only the writer can change a note."
        )
        return CodedHTTPError(403, detail, exc.code)
    if isinstance(exc, NoteExistsError):
        return CodedHTTPError(409, "You already wrote a note on this entry.", "note_exists")
    if isinstance(exc, NoteNotFoundError):
        return HTTPException(status_code=404, detail="Note not found.")
    if isinstance(exc, AlreadySharedError):
        return CodedHTTPError(409, "This entry has already been shared with the elders.", "already_shared")
    if isinstance(exc, InsideCareError):
        return CodedHTTPError(
            409, "An entry inside a care has no conversation: use the care's stream.", "inside_care"
        )
    if isinstance(exc, NotOnEntryError):
        return CodedHTTPError(
            403, "Only the author or someone who took part can share this entry.", "not_on_entry"
        )
    raise exc


def _people(refs: list[CarePersonRefSchema]) -> list[PersonKey]:
    people: list[PersonKey] = []
    for ref in refs:
        if (ref.member_id is None) == (ref.guest_id is None):
            raise CareLogInvalidError("people", "Each person is a member or a guest, not both.")
        people.append(
            ("member", ref.member_id) if ref.member_id is not None else ("guest", ref.guest_id or 0)
        )
    return people


def _entry_or_404(db: MembersSessionDep, entry_id: int, ctx: CareContext) -> CareLogEntry:
    """The entry when the caller sees it (rule 8): 404 for a missing, deleted or hidden one."""
    entry = get_entry(db, entry_id)
    if entry is None or not entry_visible(db, ctx.viewer, entry_id):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return entry


def _author_only(entry: CareLogEntry, ctx: CareContext) -> None:
    if entry.author_user_id != ctx.claims.sub:
        raise CodedHTTPError(403, "Only the author can do this.", "author")


def _author_or_participant(entry: CareLogEntry, ctx: CareContext) -> None:
    if entry.author_user_id != ctx.claims.sub and not is_participant(
        entry, ctx.member.id if ctx.member is not None else None
    ):
        raise CodedHTTPError(403, "Only the author or someone it was planned with can do this.", "author")


def _schema(db: MembersSessionDep, ctx: CareContext, entry: CareLogEntry) -> CareLogEntrySchema:
    return entry_schemas(db, ctx, [entry], now=church_now())[0]


@router.get(
    "/people-search",
    name="search_care_log_people",
    description="Active members and guests the caller may log care about, matching a name (at most 10)",
    dependencies=[_can_create],
)
def get_people_search(
    db: MembersSessionDep, ctx: CareContextDep, q: Annotated[str, Query(max_length=100)] = ""
) -> list[CarePersonSearchRowSchema]:
    return [
        CarePersonSearchRowSchema(
            person=PersonSchema(type=row.person[0], id=row.person[1], name=row.name),
            groups=[
                TagSearchGroupSchema(id=g.id, name=g.name, audience=g.audience, role=g.role)
                for g in row.groups
            ],
            phone_last4=row.phone_last4,
        )
        for row in search_people(db, ctx.viewer, q)
    ]


@router.post(
    "",
    name="create_care_log_entry",
    description="Log a call, messages, a meeting, a visit, something we heard or a note, done or planned",
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_create],
)
def post_entry(
    body: CareLogCreateSchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
    background_tasks: BackgroundTasks,
) -> CareLogCreatedSchema:
    author = _linked_member(member)
    share_message = _share_message(body.share_with_elders, body.share_message)
    if body.share_with_elders:
        ensure_sharing_enabled()
    in_care = body.care_case_id is not None
    share_event_id: int | None = None
    try:
        source = source_input(body.source) if body.source is not None else None
        if source is not None:
            ref = resolve_source(db, source)
            if not source_visible(ref, ctx):
                raise SourceNotFoundError
            if source.kind == CareLogSourceKind.SECTION and not ref.held:
                raise CareLogInvalidError("source", "A meeting that wasn't held has no sections.")
        if body.next_check_in_on is not None and not in_care:
            raise CareLogInvalidError("check_in", "A check-in belongs to a care: send `careCaseId`.")
        if in_care and body.visibility is not None:
            raise CareLogInvalidError("visibility", "An entry inside a care follows the care's audience.")
        fields = CareLogFields(
            kind=body.kind,
            status=body.status,
            meeting_mode=meeting_mode_from_api(body.meeting_mode),
            occurred_on=body.occurred_on,
            occurred_at_time=body.occurred_at_time,
            text=body.text,
            heard_from=body.heard_from,
            others=body.others,
            visibility=None if in_care else (body.visibility or CareLogVisibility.LEADERS),
            people=_people(body.people),
            participants=body.participants,
        )
        if body.care_case_id is not None:
            if not care_can_open(db, ctx.viewer, body.care_case_id):
                raise HTTPException(status_code=404, detail="Care not found.")
            if not has_permission(ctx.claims, "care", "update"):
                raise CareForbiddenError("care_update", "You can't write inside a care.")
            written = create_entry_in_care(
                db,
                ctx.viewer,
                body.care_case_id,
                fields,
                author_user_id=ctx.claims.sub,
                author_member_id=author.id,
                source=source,
                next_check_in_on=body.next_check_in_on,
                today=church_today(),
                share=body.share_with_elders,
                share_message=share_message,
            )
            if written.share_event_id is not None:
                background_tasks.add_task(run_fast_path, written.share_event_id)
            entry = get_entry(db, written.entry_id)
            if entry is None:  # pragma: no cover - just committed
                raise HTTPException(status_code=404, detail=_NOT_FOUND)
            return CareLogCreatedSchema.model_validate(
                _schema(db, ctx, entry), from_attributes=True
            ).model_copy(
                update={
                    "next_check_in_on": written.next_check_in_on,
                    "check_in_moved": written.check_in_moved,
                }
            )
        entry, share_event_id, comment_event_id = create_entry(
            db,
            ctx.viewer,
            fields,
            author_user_id=ctx.claims.sub,
            author_member_id=author.id,
            source=source,
            today=church_today(),
            share=body.share_with_elders,
            share_message=share_message,
            share_side=comment_side(ctx.claims),
        )
    except (
        CareLogInvalidError,
        PersonNotFoundError,
        SourceNotFoundError,
        CareForbiddenError,
        CareConflictError,
        CareNotFoundError,
        InsideCareError,
    ) as exc:
        raise _http_error(exc) from exc
    if share_event_id is not None:
        background_tasks.add_task(run_fast_path, share_event_id)
    if comment_event_id is not None:
        background_tasks.add_task(run_fast_path, comment_event_id)
    return CareLogCreatedSchema.model_validate(_schema(db, ctx, entry), from_attributes=True)


@router.get(
    "",
    name="list_care_log_entries",
    description=(
        "The care calendar's feed: the entries the caller may see from `from` through `to` (at most 63 "
        "days), not cancelled or deleted, by date and time"
    ),
    dependencies=[_can_view],
)
def get_entries(
    db: MembersSessionDep,
    ctx: CareContextDep,
    from_: Annotated[date, Query(alias="from")],
    to: date,
    mine: bool = False,
    group_id: Annotated[int | None, Query(alias="groupId")] = None,
    kind: Annotated[list[CareLogKind] | None, Query()] = None,
) -> list[CareLogEntrySchema]:
    if group_id is not None:
        # careLog: all reaches every group; otherwise the small group scope (the groups they lead).
        reach = ctx.viewer.sees_all or (ctx.group_scope is not None and ctx.group_scope.includes(group_id))
        if not reach or db.get(SmallGroup, group_id) is None:
            raise HTTPException(status_code=404, detail="Small group not found.")
    try:
        entries = entries_in_range(
            db,
            ctx.viewer,
            from_=from_,
            to=to,
            mine=mine,
            small_group_id=group_id,
            kinds=list(dict.fromkeys(kind or [])),
        )
    except CareLogInvalidError as exc:
        raise _http_error(exc) from exc
    return entry_schemas(db, ctx, entries, now=church_now())


@router.post(
    "/audience",
    name="care_log_audience",
    description=(
        "For an entry not saved yet: which people picked as 'with whom' would gain it, because their own "
        "permissions wouldn't show it otherwise? `gains` is null when that isn't known (auth-server "
        "couldn't be asked)"
    ),
    dependencies=[_can_create],
)
def post_audience(
    body: CareAudienceBodySchema, db: MembersSessionDep, ctx: CareContextDep
) -> CareAudienceSchema:
    try:
        people = list(dict.fromkeys(_people(body.people)))
        participants = list(dict.fromkeys(body.participants))
        if len(people) > MAX_PEOPLE:
            raise CareLogInvalidError("people", f"An entry can be about at most {MAX_PEOPLE} people.")
        if not 1 <= len(participants) <= MAX_PARTICIPANTS:
            raise CareLogInvalidError(
                "participants", f"Pick between 1 and {MAX_PARTICIPANTS} people to check."
            )
        if body.care_case_id is not None:
            # Inside a care the care's audience decides: the caller must open it, and the people are the
            # care's own, so there is no scope to check.
            if not care_can_open(db, ctx.viewer, body.care_case_id):
                raise HTTPException(status_code=404, detail="Care not found.")
        else:
            # The same reach as logging: nobody learns about people outside their own scope.
            check_people(db, ctx.viewer, people)
        users = participant_users(db, participants)
        user_ids = {member_id: user_id for member_id, (_, user_id) in users.items()}
    except (CareLogInvalidError, PersonNotFoundError) as exc:
        raise _http_error(exc) from exc
    # Never hold a transaction open across the call to auth-server.
    db.rollback()
    # Only the participants whose answer depends on their permissions: never the caller's own member nor
    # one of the people (both are left out of `gains` anyway), so a lone self-pick stays `[]` offline.
    caller_member_id = ctx.member.id if ctx.member is not None else None
    people_member_ids = {i for kind, i in people if kind == "member"}
    wanted = {
        user_id
        for member_id, user_id in user_ids.items()
        if user_id is not None and member_id != caller_member_id and member_id not in people_member_ids
    }
    perms_by_user: dict[str, Perms] | None = {}
    if wanted:
        try:
            perms_by_user = permissions_for(current_church().id, wanted)
        except (AuthServerUnavailable, RuntimeError, KeyError, ValueError) as exc:
            # Unreachable, not configured or an answer we can't read: unknown, never a 5xx.
            logger.warning("care log audience: permissions unavailable (%s)", type(exc).__name__)
            perms_by_user = None
    if body.care_case_id is not None:
        gaining = participants_gaining_in_care(
            db,
            care_id=body.care_case_id,
            participants=participants,
            user_ids=user_ids,
            people=people,
            perms_by_user=perms_by_user,
            caller_member_id=caller_member_id,
        )
    else:
        gaining = participants_gaining(
            db,
            participants=participants,
            user_ids=user_ids,
            people=people,
            visibility=body.visibility,
            perms_by_user=perms_by_user,
            caller_member_id=caller_member_id,
        )
    if gaining is None:
        return CareAudienceSchema(gains=None)
    return CareAudienceSchema(gains=[CareAudienceGainSchema(member_id=m, name=users[m][0]) for m in gaining])


@router.get(
    "/coming-up",
    name="get_care_log_coming_up",
    description=(
        "The caller's own planned entries (as author or taking part): the past-due ones to record, "
        "then those in the next 7 days"
    ),
    dependencies=[_can_view],
)
def get_coming_up(db: MembersSessionDep, ctx: CareContextDep) -> CareLogComingUpSchema:
    now = church_now()
    past_due, upcoming = coming_up(db, ctx.viewer, ctx.member.id if ctx.member is not None else None, now=now)
    schemas = iter(entry_schemas(db, ctx, [*past_due, *upcoming], now=now))
    return CareLogComingUpSchema(
        past_due=[next(schemas) for _ in past_due], upcoming=[next(schemas) for _ in upcoming]
    )


@router.get(
    "/{entry_id}",
    name="get_care_log_entry",
    description="One entry, when the caller may see it (404 otherwise)",
    dependencies=[_can_view],
)
def get_entry_route(entry_id: int, db: MembersSessionDep, ctx: CareContextDep) -> CareLogEntrySchema:
    return _schema(db, ctx, _entry_or_404(db, entry_id, ctx))


@router.patch(
    "/{entry_id}",
    name="update_care_log_entry",
    description="Edit your own entry, any time; a changed text keeps the old one out of sight",
    dependencies=[_can_create],
)
def patch_entry(
    entry_id: int, body: CareLogUpdateSchema, db: MembersSessionDep, ctx: CareContextDep
) -> CareLogEntrySchema:
    entry = _entry_or_404(db, entry_id, ctx)
    _author_only(entry, ctx)
    sent = body.model_fields_set
    changes = CareLogChanges()
    try:
        if "status" in sent and body.status != entry.status:
            raise CareLogInvalidError("status", "Complete or cancel a plan instead of changing its status.")
        if "source" in sent:
            raise CareLogInvalidError("source", "The source of an entry doesn't change.")
        if "kind" in sent:
            if body.kind is None:
                raise CareLogInvalidError("kind", "The kind can't be empty.")
            changes["kind"] = body.kind
        if "occurred_on" in sent:
            if body.occurred_on is None:
                raise CareLogInvalidError("date", "The date can't be empty.")
            changes["occurred_on"] = body.occurred_on
        if "visibility" in sent:
            if body.visibility is None:
                raise CareLogInvalidError("visibility", "The visibility can't be empty.")
            changes["visibility"] = body.visibility
        if "meeting_mode" in sent:
            changes["meeting_mode"] = meeting_mode_from_api(body.meeting_mode)
        if "occurred_at_time" in sent:
            changes["occurred_at_time"] = body.occurred_at_time
        if "text" in sent:
            changes["text"] = body.text
        if "heard_from" in sent:
            changes["heard_from"] = body.heard_from
        if "others" in sent:
            changes["others"] = body.others
        if "people" in sent:
            changes["people"] = _people(body.people or [])
        if "participants" in sent:
            changes["participants"] = body.participants or []
        entry = update_entry(db, ctx.viewer, entry, changes, today=church_today())
    except (CareLogInvalidError, PersonNotFoundError, EntryGoneError) as exc:
        raise _http_error(exc) from exc
    return _schema(db, ctx, entry)


@router.delete(
    "/{entry_id}",
    name="delete_care_log_entry",
    description="Delete your own entry (it disappears from the timelines and the lists)",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_create],
)
def delete_entry_route(entry_id: int, db: MembersSessionDep, ctx: CareContextDep) -> Response:
    entry = _entry_or_404(db, entry_id, ctx)
    _author_only(entry, ctx)
    delete_entry(db, entry)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{entry_id}/complete",
    name="complete_care_log_entry",
    description="Record how a planned entry went: it becomes done (the author or someone planned with)",
    dependencies=[_can_create],
)
def post_complete(
    entry_id: int,
    body: CareLogCompleteSchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    background_tasks: BackgroundTasks,
) -> CareLogEntrySchema:
    entry = _entry_or_404(db, entry_id, ctx)
    _author_or_participant(entry, ctx)
    share_message = _share_message(body.share_with_elders, body.share_message)
    share_by: tuple[str, int] | None = None
    if body.share_with_elders:
        ensure_sharing_enabled()
        if ctx.member is None:
            raise CodedHTTPError(409, "Link your account to a member to share care.", "link_member")
        share_by = (ctx.claims.sub, ctx.member.id)
    try:
        entry, share_event_id, comment_event_id = complete_entry(
            db,
            entry,
            text=body.text,
            occurred_on=body.occurred_on,
            today=church_today(),
            user_id=ctx.claims.sub,
            share_by=share_by,
            share_message=share_message,
            share_side=comment_side(ctx.claims),
        )
    except (CareLogInvalidError, NotPlannedError, EntryGoneError, InsideCareError) as exc:
        raise _http_error(exc) from exc
    if share_event_id is not None:
        background_tasks.add_task(run_fast_path, share_event_id)
    if comment_event_id is not None:
        background_tasks.add_task(run_fast_path, comment_event_id)
    return _schema(db, ctx, entry)


@router.post(
    "/{entry_id}/cancel",
    name="cancel_care_log_entry",
    description="Cancel a planned entry; it stays visible as cancelled (the author or someone planned with)",
    dependencies=[_can_create],
)
def post_cancel(
    entry_id: int, db: MembersSessionDep, ctx: CareContextDep, body: CareLogCancelSchema | None = None
) -> CareLogEntrySchema:
    entry = _entry_or_404(db, entry_id, ctx)
    _author_or_participant(entry, ctx)
    try:
        entry = cancel_entry(
            db, entry, reason=body.reason if body is not None else None, user_id=ctx.claims.sub
        )
    except (CareLogInvalidError, NotPlannedError, EntryGoneError) as exc:
        raise _http_error(exc) from exc
    return _schema(db, ctx, entry)


@router.post(
    "/{entry_id}/notes",
    name="create_care_log_entry_note",
    description=(
        "Write your own note on a done entry with participants, as its author or one of them (one each)"
    ),
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_create],
)
def post_note(
    entry_id: int,
    body: CareLogNoteBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareLogEntrySchema:
    entry = _entry_or_404(db, entry_id, ctx)
    writer = _linked_member(member)
    try:
        entry = add_note(db, entry, user_id=ctx.claims.sub, member_id=writer.id, text=body.text)
    except (CareLogInvalidError, NoteNotAllowedError, NoteExistsError, EntryGoneError) as exc:
        raise _http_error(exc) from exc
    return _schema(db, ctx, entry)


@router.patch(
    "/{entry_id}/notes/{note_id}",
    name="update_care_log_entry_note",
    description="Edit your own note, any time; the earlier text stays out of sight",
    dependencies=[_can_create],
)
def patch_note(
    entry_id: int, note_id: int, body: CareLogNoteBodySchema, db: MembersSessionDep, ctx: CareContextDep
) -> CareLogEntrySchema:
    _entry_or_404(db, entry_id, ctx)
    try:
        entry = edit_note(db, entry_id, note_id, user_id=ctx.claims.sub, text=body.text)
    except (CareLogInvalidError, NoteNotAllowedError, NoteNotFoundError, EntryGoneError) as exc:
        raise _http_error(exc) from exc
    return _schema(db, ctx, entry)


@router.delete(
    "/{entry_id}/notes/{note_id}",
    name="delete_care_log_entry_note",
    description="Delete your own note (it just disappears; you can write a new one)",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_create],
)
def delete_note_route(entry_id: int, note_id: int, db: MembersSessionDep, ctx: CareContextDep) -> Response:
    _entry_or_404(db, entry_id, ctx)
    try:
        delete_note(db, entry_id, note_id, user_id=ctx.claims.sub)
    except (NoteNotAllowedError, NoteNotFoundError, EntryGoneError) as exc:
        raise _http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{entry_id}/share",
    name="share_care_log_entry",
    description=(
        "Share a done care log entry with the elders (once per entry, author or participant);"
        " an optional message becomes the conversation's first comment"
    ),
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_create],
)
def post_share(
    entry_id: int,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
    background_tasks: BackgroundTasks,
    body: CareLogShareBodySchema | None = None,
) -> CareLogShareSchema:
    ensure_sharing_enabled()
    entry = _entry_or_404(db, entry_id, ctx)
    if member is None:
        raise CodedHTTPError(409, "Link your account to a member to share care.", "link_member")
    # Care-sharing rule 22: a message becomes the thread's first comment, in the share's transaction.
    message = (body.message if body is not None else None) or None
    try:
        share, event_id, comment_event_id = share_entry(
            db,
            entry,
            user_id=ctx.claims.sub,
            member_id=member.id,
            message=message,
            side=comment_side(ctx.claims),
        )
    except (
        CareLogInvalidError,
        AlreadySharedError,
        NotOnEntryError,
        EntryGoneError,
        InsideCareError,
    ) as exc:
        raise _http_error(exc) from exc
    background_tasks.add_task(run_fast_path, event_id)
    if comment_event_id is not None:
        background_tasks.add_task(run_fast_path, comment_event_id)
    return share_schema(share, caller_user_id=ctx.claims.sub)


@router.post(
    "/{entry_id}/seen",
    name="mark_care_log_share_seen",
    description="Mark a shared care log entry as seen by the caller (no-op 204 if not a recipient)",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_view],
)
def post_seen(entry_id: int, db: MembersSessionDep, ctx: CareContextDep) -> Response:
    entry = _entry_or_404(db, entry_id, ctx)
    mark_share_seen(db, entry.id, ctx.claims.sub)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
