"""Cares (care spec, Part 2): `/care-cases`. Who may open one is `care_visible_condition` (rule 18);
outside it every route is 404 and the care appears nowhere. Manage = an owner or `care: all` (403
`owner` otherwise). Every write needs a linked member (409 `link`) and returns the whole detail."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from membership_management.api.care_access import CareContext, CareContextDep
from membership_management.api.care_cases import care_detail
from membership_management.api.care_log import source_input, source_visible
from membership_management.api.care_owners import OwnersUnavailableError, care_view_user_ids
from membership_management.api.church_time import church_now, church_today
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, require_permission
from membership_management.api.rate_limit import default_user_rate_limit
from membership_management.api.schemas.care_cases import (
    CareCaseDetailSchema,
    CareCaseListSchema,
    CareCaseRowSchema,
    CareCaseStartSchema,
    CareCaseUpdateSchema,
    CareCountsSchema,
    CareLastUpdateSchema,
    CareLinkBodySchema,
    CareLinkedAttendanceSchema,
    CareLinkedConversationSchema,
    CareLinkedRefSchema,
    CareLinkedSchema,
    CareLinkedSectionSchema,
    CareMovePreviewSchema,
    CareOwnerBodySchema,
    CareOwnerChangeSchema,
    CarePrayerRowSchema,
    CareRefSchema,
    CareRowGroupSchema,
    CareRowPersonSchema,
    CareSourceInputSchema,
    CareStatusBodySchema,
    CareWhoSchema,
)
from membership_management.api.schemas.care_log import CareLogSourceInputSchema, CarePersonRefSchema
from membership_management.api.tenant import get_church_context
from membership_management.data.care.case_lists import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    TABS,
    care_counts,
    care_rows,
    group_exists,
    linked_cares,
    list_care_ids,
    prayer_summaries,
    read_marks,
)
from membership_management.data.care.case_services import (
    CareChanges,
    CareConflictError,
    CareForbiddenError,
    CareNotFoundError,
    CareStart,
    add_entry_link,
    add_link,
    add_owner,
    care_can_open,
    check_in_state,
    get_care,
    is_manager,
    is_unread,
    mark_read,
    move_preview,
    owner_members,
    owner_options,
    remove_link,
    remove_owner,
    set_status,
    start_care,
    take_care,
    update_care,
)
from membership_management.data.care.models import CareCase, CareLogSourceKind, CareVisibility
from membership_management.data.care.results import SourceInput
from membership_management.data.care.services import (
    CareLogInvalidError,
    PersonNotFoundError,
    SourceNotFoundError,
    resolve_source,
    source_refs,
)
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import ReportSection
from membership_management.data.small_groups.results import PersonKey

MAX_LINKED_REPORTS = 100

router = APIRouter(
    prefix="/care-cases",
    tags=["care"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)

_can_view = Depends(require_permission("care", "view"))
_can_create = Depends(require_permission("care", "create"))
_can_update = Depends(require_permission("care", "update"))

_NOT_FOUND = "Care not found."


def linked_member(member: Member | None) -> Member:
    """Every write needs a linked member, like conversations rule 5."""
    if member is None:
        raise CodedHTTPError(409, "Link your account to a member to follow up on cares.", "link")
    return member


def http_error(exc: Exception) -> HTTPException:
    """Map a care domain error to its HTTP error."""
    if isinstance(exc, CareLogInvalidError):
        return CodedHTTPError(422, exc.message, exc.code)
    if isinstance(exc, CareConflictError):
        return CodedHTTPError(409, exc.message, exc.code)
    if isinstance(exc, CareForbiddenError):
        return CodedHTTPError(403, exc.message, exc.code)
    if isinstance(exc, PersonNotFoundError):
        return HTTPException(status_code=404, detail="Person not found.")
    if isinstance(exc, SourceNotFoundError):
        return HTTPException(status_code=404, detail="Source not found.")
    if isinstance(exc, CareNotFoundError):
        return HTTPException(status_code=404, detail=_NOT_FOUND)
    if isinstance(exc, OwnersUnavailableError):
        return CodedHTTPError(
            503, "The list of people who can own a care couldn't be loaded.", "owners_unavailable"
        )
    raise exc


def people_keys(refs: list[CarePersonRefSchema]) -> list[PersonKey]:
    people: list[PersonKey] = []
    for ref in refs:
        if (ref.member_id is None) == (ref.guest_id is None):
            raise CareLogInvalidError("people", "Each person is a member or a guest, not both.")
        people.append(
            ("member", ref.member_id) if ref.member_id is not None else ("guest", ref.guest_id or 0)
        )
    return people


def open_or_404(db: MembersSessionDep, care_id: int, ctx: CareContext) -> CareCase:
    """The care when the caller can open it (rule 19): 404 for a missing one or one outside the audience."""
    care = get_care(db, care_id) if care_can_open(db, ctx.viewer, care_id) else None
    if care is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return care


def detail_of(db: MembersSessionDep, ctx: CareContext, care_id: int) -> CareCaseDetailSchema:
    """The care after a write. `canOpen` is false when the write took the caller's own access away."""
    care = get_care(db, care_id)
    if care is None:  # pragma: no cover - cares are never deleted
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return care_detail(
        db,
        ctx,
        care,
        now=church_now(),
        today=church_today(),
        can_open=care_can_open(db, ctx.viewer, care_id),
    )


def source_of(
    db: MembersSessionDep, ctx: CareContext, source: CareSourceInputSchema
) -> tuple[SourceInput | None, int | None]:
    """What a care starts from or links to: a report row, section or thread the caller sees (a hidden one
    is a 404), or a care log entry (its id, checked when it moves in)."""
    if source.kind == "careLogEntry":
        if source.entry_id is None:
            raise CareLogInvalidError("source", "An entry source needs an entry.")
        return None, source.entry_id
    named = source_input(
        CareLogSourceInputSchema(
            kind=CareLogSourceKind(source.kind),
            report_id=source.report_id,
            member_id=source.member_id,
            guest_id=source.guest_id,
            section=source.section,
            conversation_id=source.conversation_id,
        )
    )
    ref = resolve_source(db, named)
    if not source_visible(ref, ctx):
        raise SourceNotFoundError
    if named.kind == CareLogSourceKind.SECTION and not ref.held:
        raise CareLogInvalidError("source", "A meeting that wasn't held has no sections.")
    return named, None


def allowed_owner_users(db: MembersSessionDep) -> frozenset[str]:
    """Users who hold `care: view`, asked of auth-server **outside** the database transaction (rule 27)."""
    db.rollback()
    try:
        return care_view_user_ids()
    except OwnersUnavailableError as exc:
        raise http_error(exc) from exc


@router.post(
    "",
    name="start_care",
    description="Start a care: title, people, what's going on, who can see it, owners and the next check-in",
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_create],
)
def post_care(
    body: CareCaseStartSchema, db: MembersSessionDep, ctx: CareContextDep, member: CurrentMemberDep
) -> CareCaseDetailSchema:
    author_id = linked_member(member).id
    user_id = ctx.claims.sub
    try:
        people = people_keys(body.people)
        source, entry_id = (None, None) if body.source is None else source_of(db, ctx, body.source)
        owners: list[Member] = []
        if body.owners:
            owners = owner_members(
                db, body.owners, allowed_owner_users(db), [i for kind, i in people if kind == "member"]
            )
        care_id = start_care(
            db,
            ctx.viewer,
            CareStart(
                title=body.title,
                description=body.description,
                people=people,
                others=body.others,
                visibility=body.visibility,
                urgent=body.urgent,
                next_check_in_on=body.next_check_in_on,
                prayer_summary=body.prayer_summary,
            ),
            owners=owners,
            user_id=user_id,
            member_id=author_id,
            today=church_today(),
            source=source,
            entry_id=entry_id,
        )
    except (
        CareLogInvalidError,
        PersonNotFoundError,
        OwnersUnavailableError,
        SourceNotFoundError,
        CareConflictError,
        CareForbiddenError,
        CareNotFoundError,
    ) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.get(
    "",
    name="list_cares",
    description=(
        "The Care list, one tab at a time (attention, open, unread, closed): only cares the caller can open"
    ),
    dependencies=[_can_view],
)
def get_cares(
    db: MembersSessionDep,
    ctx: CareContextDep,
    tab: str = "",
    mine: bool = False,
    urgent: bool = False,
    group_id: Annotated[int | None, Query(alias="groupId")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> CareCaseListSchema:
    if tab not in TABS:
        raise CodedHTTPError(422, "The tab is attention, open, unread or closed.", "tab")
    if group_id is not None:
        # The care log's reach: `care: all` and `careLog: all` any group, otherwise the groups they lead.
        reach = ctx.viewer.care_all or ctx.viewer.sees_all
        reach = reach or (ctx.group_scope is not None and ctx.group_scope.includes(group_id))
        if not reach or not group_exists(db, group_id):
            raise HTTPException(status_code=404, detail="Small group not found.")
    today = church_today()
    ids, total = list_care_ids(
        db,
        ctx.viewer,
        tab,
        today=today,
        mine=mine,
        urgent=urgent,
        group_id=group_id,
        page=page,
        page_size=page_size,
    )
    rows = care_rows(db, ctx.viewer, ids)
    marks = read_marks(db, ids, ctx.claims.sub)
    return CareCaseListSchema(
        items=[
            CareCaseRowSchema(
                id=row.care.id,
                title=row.care.title,
                status=row.care.status,
                urgent=row.care.urgent,
                visibility=row.care.visibility,
                people=[
                    CareRowPersonSchema(
                        member_id=p.member_id,
                        guest_id=p.guest_id,
                        name=p.member.name if p.member is not None else p.guest.name if p.guest else "",
                    )
                    for p in row.care.people
                ],
                groups=[CareRowGroupSchema(id=g.id, name=g.name) for g in row.groups],
                owners=[CareWhoSchema(member_id=o.member_id, name=o.member.name) for o in row.care.owners],
                needs_owner=not row.care.owners,
                next_check_in_on=row.care.next_check_in_on,
                check_in=check_in_state(row.care.next_check_in_on, today),
                last_update=(
                    CareLastUpdateSchema(
                        at=row.last_update.at,
                        by=CareWhoSchema(
                            member_id=row.last_update.by_member_id, name=row.last_update.by_name
                        ),
                        text=row.last_update.text,
                        event_kind=row.last_update.event_kind,
                    )
                    if row.last_update is not None
                    else None
                ),
                unread=is_unread(row.care, marks.get(row.care.id), ctx.claims.sub),
                last_activity_at=row.care.last_activity_at,
                closed_at=row.care.closed_at,
            )
            for row in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/counts",
    name="care_counts",
    description="The numbers on the Care tabs and the sidebar badge",
    dependencies=[_can_view],
)
def get_counts(db: MembersSessionDep, ctx: CareContextDep) -> CareCountsSchema:
    counts = care_counts(db, ctx.viewer, today=church_today())
    return CareCountsSchema(
        attention=counts.attention,
        open=counts.open,
        unread=counts.unread,
        prayer=counts.prayer,
        closed=counts.closed,
        badge=counts.badge,
    )


@router.get(
    "/prayer-summaries",
    name="care_prayer_summaries",
    description=(
        "The prayer summaries shared from open and monitoring cares, whatever the caller can open: the "
        "care (id and title) only comes with the ones they can"
    ),
    dependencies=[_can_view],
)
def get_prayer_summaries(db: MembersSessionDep, ctx: CareContextDep) -> list[CarePrayerRowSchema]:
    return [
        CarePrayerRowSchema(
            text=summary.text,
            shared_by=(
                CareWhoSchema(member_id=summary.shared_by.id, name=summary.shared_by.name)
                if summary.shared_by is not None
                else None
            ),
            shared_at=summary.shared_at,
            care_case=(
                CareRefSchema(id=summary.care_id, title=summary.care_title or "")
                if summary.care_id is not None
                else None
            ),
        )
        for summary in prayer_summaries(db, ctx.viewer)
    ]


@router.get(
    "/owner-options",
    name="care_owner_options",
    description=(
        "Who can be made an owner: active members whose account holds `care: view`, by name (at most 10); "
        "503 `owners_unavailable` when auth-server can't be asked"
    ),
    dependencies=[_can_view],
)
def get_owner_options(
    db: MembersSessionDep, q: Annotated[str, Query(max_length=100)] = ""
) -> list[CareWhoSchema]:
    allowed = allowed_owner_users(db)
    return [CareWhoSchema(member_id=m.id, name=m.name) for m in owner_options(db, allowed, q)]


@router.get(
    "/linked",
    name="care_linked",
    description=(
        "Which cares are linked to these reports' rows, sections and threads (`reportIds=1,2,3`, at most "
        "100): only cares the caller can open"
    ),
    dependencies=[_can_view],
)
def get_linked(
    db: MembersSessionDep,
    ctx: CareContextDep,
    report_ids: Annotated[str, Query(alias="reportIds", max_length=1000)] = "",
) -> list[CareLinkedSchema]:
    try:
        ids = [int(part) for part in report_ids.split(",") if part.strip()]
    except ValueError:
        ids = []
    if not ids or len(ids) > MAX_LINKED_REPORTS:
        raise CodedHTTPError(422, "Send between 1 and 100 report ids, separated by commas.", "report_ids")
    results: list[CareLinkedSchema] = []
    found = linked_cares(db, ctx.viewer, list(dict.fromkeys(ids)))
    refs = source_refs(db, [linked.link for linked in found])
    for linked in found:
        # Rules 12, 36: a link whose source the caller can't open says nothing about it, even though the
        # caller can open the care.
        ref = refs.get(linked.link.id)
        if ref is None or not source_visible(ref, ctx):
            continue
        anchor: CareLinkedAttendanceSchema | CareLinkedSectionSchema | CareLinkedConversationSchema
        if linked.kind == "attendance":
            anchor = CareLinkedAttendanceSchema(member_id=linked.member_id, guest_id=linked.guest_id)
        elif linked.kind == "section" and linked.section is not None:
            anchor = CareLinkedSectionSchema(section=ReportSection(linked.section))
        elif linked.conversation_id is not None:
            anchor = CareLinkedConversationSchema(conversation_id=linked.conversation_id)
        else:  # pragma: no cover - a link row always has its anchor while its report exists
            continue
        results.append(
            CareLinkedSchema(
                report_id=linked.report_id,
                anchor=anchor,
                care_case=CareLinkedRefSchema(
                    id=linked.care_id, title=linked.care_title, status=linked.care_status
                ),
            )
        )
    return results


@router.get(
    "/move-preview",
    name="care_move_preview",
    description=(
        "Before moving a care log entry under a care (or starting one from it): does it narrow or widen who "
        "sees the entry? Send `careCaseId`, or the `visibility` the new care would have"
    ),
    dependencies=[_can_view],
)
def get_move_preview(
    db: MembersSessionDep,
    ctx: CareContextDep,
    entry_id: Annotated[int, Query(alias="entryId")],
    care_case_id: Annotated[int | None, Query(alias="careCaseId")] = None,
    visibility: CareVisibility | None = None,
) -> CareMovePreviewSchema:
    try:
        if care_case_id is not None:
            care = open_or_404(db, care_case_id, ctx)
            after = care.visibility
        elif visibility is not None:
            after = visibility
        else:
            raise CareLogInvalidError("visibility", "Say which care, or who could see the new one.")
        preview = move_preview(db, ctx.viewer, entry_id, after)
    except (CareLogInvalidError, CareConflictError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    return CareMovePreviewSchema(
        entry_id=preview.entry_id,
        before="private" if preview.before == "private" else "leaders",
        after=preview.after,
        change=preview.change,
        participants=[CareWhoSchema(member_id=m, name=n) for m, n in preview.participants],
    )


@router.get(
    "/{care_id}",
    name="get_care",
    description="One care with its people, owners, links and stream, if the caller may open it (else 404)",
    dependencies=[_can_view],
)
def get_care_route(care_id: int, db: MembersSessionDep, ctx: CareContextDep) -> CareCaseDetailSchema:
    care = open_or_404(db, care_id, ctx)
    return care_detail(db, ctx, care, now=church_now(), today=church_today())


@router.patch(
    "/{care_id}",
    name="update_care",
    description="Edit a care (a manager): text, people, visibility, the urgent flag, prayer summary",
    dependencies=[_can_update],
)
def patch_care(
    care_id: int,
    body: CareCaseUpdateSchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareCaseDetailSchema:
    open_or_404(db, care_id, ctx)
    editor_id = linked_member(member).id
    sent = body.model_fields_set
    changes = CareChanges()
    try:
        for name in ("title", "description"):
            if name in sent:
                value = getattr(body, name)
                if value is None:
                    raise CareLogInvalidError(name, f"The {name} can't be empty.")
                changes[name] = value
        if "others" in sent:
            changes["others"] = body.others
        if "people" in sent:
            if body.people is None:
                raise CareLogInvalidError("people", "Pick at least one person.")
            changes["people"] = people_keys(body.people)
        if "visibility" in sent:
            if body.visibility is None:
                raise CareLogInvalidError("visibility", "Choose who can see this care.")
            changes["visibility"] = CareVisibility(body.visibility)
        if "urgent" in sent:
            if body.urgent is None:
                raise CareLogInvalidError("urgent", "Urgent is on or off.")
            changes["urgent"] = body.urgent
        if "prayer_summary" in sent:
            changes["prayer_summary"] = body.prayer_summary
        update_care(db, ctx.viewer, care_id, changes, user_id=ctx.claims.sub, member_id=editor_id)
    except (CareLogInvalidError, PersonNotFoundError, CareForbiddenError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.post(
    "/{care_id}/status",
    name="set_care_status",
    description="Move a care between open and monitoring, close it with a note or reopen it (a manager)",
    dependencies=[_can_update],
)
def post_status(
    care_id: int,
    body: CareStatusBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareCaseDetailSchema:
    open_or_404(db, care_id, ctx)
    actor_id = linked_member(member).id
    try:
        set_status(
            db,
            ctx.viewer,
            care_id,
            status=body.status,
            next_check_in_on=body.next_check_in_on,
            closing_note=body.closing_note,
            user_id=ctx.claims.sub,
            member_id=actor_id,
            today=church_today(),
        )
    except (CareLogInvalidError, CareConflictError, CareForbiddenError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.post(
    "/{care_id}/take",
    name="take_care",
    description="Become the owner of a care that has none",
    dependencies=[_can_update],
)
def post_take(
    care_id: int, db: MembersSessionDep, ctx: CareContextDep, member: CurrentMemberDep
) -> CareCaseDetailSchema:
    open_or_404(db, care_id, ctx)
    taker = linked_member(member)
    try:
        take_care(db, care_id, user_id=ctx.claims.sub, member=taker)
    except (CareLogInvalidError, CareConflictError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.post(
    "/{care_id}/owners",
    name="add_care_owner",
    description="Add an owner (a manager); an elder steps in next to the leader",
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_update],
)
def post_owner(
    care_id: int,
    body: CareOwnerBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareOwnerChangeSchema:
    care = open_or_404(db, care_id, ctx)
    actor_id = linked_member(member).id
    try:
        # Manage first (403 `owner`): a non-manager gets neither a validation answer nor an auth-server call.
        if not is_manager(ctx.viewer, care):
            raise CareForbiddenError("owner", "Only an owner of this care, or an elder, can do this.")
        people_members = [p.member_id for p in care.people if p.member_id is not None]
        owner = owner_members(db, [body.member_id], allowed_owner_users(db), people_members)[0]
        add_owner(db, ctx.viewer, care_id, owner, user_id=ctx.claims.sub, member_id=actor_id)
    except (CareLogInvalidError, CareConflictError, CareForbiddenError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    detail = detail_of(db, ctx, care_id)
    # From the detail read after the write, so the flag always matches the visibility it returns.
    grants_access = detail.visibility != CareVisibility.ALL_LEADERS
    return CareOwnerChangeSchema(
        **{name: getattr(detail, name) for name in detail.model_fields_set}, grants_access=grants_access
    )


@router.delete(
    "/{care_id}/owners/{owner_member_id}",
    name="remove_care_owner",
    description="Remove an owner (a manager); removing the last one makes the care need an owner again",
    dependencies=[_can_update],
)
def delete_owner(
    care_id: int,
    owner_member_id: int,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareCaseDetailSchema:
    open_or_404(db, care_id, ctx)
    actor_id = linked_member(member).id
    try:
        remove_owner(db, ctx.viewer, care_id, owner_member_id, user_id=ctx.claims.sub, member_id=actor_id)
    except (CareForbiddenError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.post(
    "/{care_id}/links",
    name="add_care_link",
    description=(
        "Link a report row, section or thread to the care, or move a care log entry into it (the caller "
        "must see it)"
    ),
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_update],
)
def post_link(
    care_id: int,
    body: CareLinkBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareCaseDetailSchema:
    open_or_404(db, care_id, ctx)
    actor_id = linked_member(member).id
    try:
        source, entry_id = source_of(db, ctx, body.source)
        if entry_id is not None:
            add_entry_link(db, ctx.viewer, care_id, entry_id, user_id=ctx.claims.sub, member_id=actor_id)
        elif source is not None:
            add_link(db, care_id, source, user_id=ctx.claims.sub, member_id=actor_id)
    except (
        CareLogInvalidError,
        SourceNotFoundError,
        CareConflictError,
        CareForbiddenError,
        CareNotFoundError,
    ) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.delete(
    "/{care_id}/links/{link_id}",
    name="remove_care_link",
    description="Unlink a source from the care (a manager); the care keeps an event saying so",
    dependencies=[_can_update],
)
def delete_link(
    care_id: int,
    link_id: int,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> CareCaseDetailSchema:
    open_or_404(db, care_id, ctx)
    actor_id = linked_member(member).id
    try:
        remove_link(db, ctx.viewer, care_id, link_id, user_id=ctx.claims.sub, member_id=actor_id)
    except (CareForbiddenError, CareNotFoundError) as exc:
        raise http_error(exc) from exc
    return detail_of(db, ctx, care_id)


@router.post(
    "/{care_id}/read",
    name="mark_care_read",
    description="Mark a care read: up to its last activity (never moved back)",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_view],
)
def post_read(care_id: int, db: MembersSessionDep, ctx: CareContextDep) -> Response:
    open_or_404(db, care_id, ctx)
    try:
        mark_read(db, care_id, ctx.claims.sub)
    except CareNotFoundError as exc:
        raise http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


__all__ = ["router"]
