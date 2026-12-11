"""Prayer requests (prayer requests spec): `/prayer-requests`. Who may open one is
`prayer_visible_condition` (rule 19); outside it every route is 404 and the request appears nowhere.
Changing needs `prayerRequest: update` and rule 20 on top (403 otherwise). Every write needs a linked
member (409 `link`)."""

from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from membership_management.api.access import draft_viewer, report_visible_to
from membership_management.api.church_time import church_timezone, church_today
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, require_permission
from membership_management.api.prayer_access import PrayerContext, PrayerContextDep
from membership_management.api.prayer_requests import detail_schema, row_schemas, stream_schemas
from membership_management.api.rate_limit import default_user_rate_limit
from membership_management.api.report_items import segment_inputs
from membership_management.api.schemas.prayer_requests import (
    PrayerCountsSchema,
    PrayerOpenListSchema,
    PrayerOpenRowSchema,
    PrayerPrayedBodySchema,
    PrayerRequestCreateSchema,
    PrayerRequestDetailSchema,
    PrayerRequestListSchema,
    PrayerRequestPatchSchema,
    PrayerStatusBodySchema,
    PrayerStreamItemSchema,
    PrayerTab,
    PrayerUpdateBodySchema,
)
from membership_management.api.tenant import get_church_context
from membership_management.data.prayer.errors import (
    PrayerConflictError,
    PrayerForbiddenError,
    PrayerGroupNotFoundError,
    PrayerInvalidError,
    PrayerNotFoundError,
    PrayerUpdateNotFoundError,
)
from membership_management.data.prayer.lists import (
    PAGE_SIZE,
    PrayerFilters,
    PrayerRow,
    build_rows,
    list_requests,
    request_counts,
)
from membership_management.data.prayer.queries import needs_update_cutoff
from membership_management.data.prayer.services import (
    Loaded,
    NewPrayerRequest,
    StatusChange,
    add_note,
    change_status,
    create_request,
    delete_note,
    delete_request,
    edit_note,
    load_visible,
    open_requests,
    still_praying,
    update_request,
)
from membership_management.data.prayer.texts import TEXT_ERRORS
from membership_management.data.small_groups.services import (
    InactiveTagError,
    ReportItemsLimitError,
    ReportItemTooLongError,
    UnknownTagError,
    get_report,
)
from membership_management.data.small_groups.timeline_services import TimelineRangeError, resolve_range

router = APIRouter(
    tags=["prayer-requests"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)

_can_view = Depends(require_permission("prayerRequest", "view"))
_can_create = Depends(require_permission("prayerRequest", "create"))
_can_update = Depends(require_permission("prayerRequest", "update"))

_NOT_FOUND = "Prayer request not found."
_LINK_DETAIL = "Link your account to a member to add a prayer request."
_LINK_TO_CHANGE = "Link your account to a member to change a prayer request."


def linked_member(ctx: PrayerContext, detail: str = _LINK_DETAIL) -> None:
    """Every write needs a linked member (rule 3), like care."""
    if ctx.member is None:
        raise CodedHTTPError(409, detail, "link")


def http_error(exc: Exception) -> HTTPException:
    """Map a prayer domain error to its HTTP error (staff-app matches on status and a phrase in `detail`,
    and on `code` where there is one)."""
    if isinstance(exc, ReportItemsLimitError):
        return HTTPException(status_code=422, detail=f"Too many items or tags in {exc.section}.")
    if isinstance(exc, ReportItemTooLongError):
        return HTTPException(
            status_code=422,
            detail=f"An item in {exc.section} is too long: items can be up to 1024 characters.",
        )
    if isinstance(exc, UnknownTagError):
        return HTTPException(status_code=422, detail="Unknown person to tag.")
    if isinstance(exc, InactiveTagError):
        return HTTPException(status_code=422, detail=f"{exc.name} is inactive and can't be tagged.")
    if isinstance(exc, PrayerInvalidError):
        return CodedHTTPError(422, exc.message, exc.code)
    if isinstance(exc, PrayerConflictError):
        return CodedHTTPError(409, exc.message, exc.code)
    if isinstance(exc, PrayerForbiddenError):
        return HTTPException(status_code=403, detail=exc.message)
    if isinstance(exc, PrayerGroupNotFoundError):
        return HTTPException(status_code=404, detail="Small group not found.")
    if isinstance(exc, PrayerUpdateNotFoundError):
        return HTTPException(status_code=404, detail="Update not found.")
    if isinstance(exc, PrayerNotFoundError):
        return HTTPException(status_code=404, detail=_NOT_FOUND)
    raise exc


_DOMAIN_ERRORS = (
    *TEXT_ERRORS,
    PrayerInvalidError,
    PrayerConflictError,
    PrayerForbiddenError,
    PrayerGroupNotFoundError,
    PrayerUpdateNotFoundError,
    PrayerNotFoundError,
)


def _filters(group_id: int | None, no_group: bool, mine: bool, q: str | None) -> PrayerFilters:
    if group_id is not None and no_group:
        raise CodedHTTPError(422, "Invalid group: use groupId or noGroup, not both.", "group")
    return PrayerFilters(group_id=group_id, no_group=no_group, mine=mine, q=(q or "").strip() or None)


def _cutoff(today: date) -> datetime:
    return needs_update_cutoff(today, church_timezone())


def _one(db: MembersSessionDep, loaded: Loaded, today: date) -> PrayerRow:
    return build_rows(db, [(loaded.request, loaded.can_change, loaded.can_delete)], _cutoff(today))[0]


@router.get(
    "/prayer-requests",
    name="list_prayer_requests",
    description="The Prayer page: one tab, filtered, cursor-paged (25); only requests the caller can see",
    dependencies=[_can_view],
)
def get_prayer_requests(
    db: MembersSessionDep,
    ctx: PrayerContextDep,
    tab: PrayerTab = "praying",
    group_id: Annotated[int | None, Query(alias="groupId")] = None,
    no_group: Annotated[bool, Query(alias="noGroup")] = False,
    mine: bool = False,
    q: Annotated[str | None, Query(max_length=200)] = None,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> PrayerRequestListSchema:
    today = church_today()
    answered_range = None
    if tab == "answered":
        try:
            answered_range = resolve_range(from_date, to_date, today=today)
        except TimelineRangeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        rows, next_cursor = list_requests(
            db,
            ctx.viewer,
            tab,
            _filters(group_id, no_group, mine, q),
            cutoff=_cutoff(today),
            answered_range=answered_range,
            cursor=cursor,
            limit=PAGE_SIZE,
        )
    except PrayerInvalidError as exc:
        raise http_error(exc) from exc
    return PrayerRequestListSchema(items=row_schemas(db, ctx, rows), next_cursor=next_cursor)


@router.get(
    "/prayer-requests/counts",
    name="get_prayer_request_counts",
    description="The number on each tab, filtered by group, mine and the search but not by tab or range",
    dependencies=[_can_view],
)
def get_prayer_request_counts(
    db: MembersSessionDep,
    ctx: PrayerContextDep,
    group_id: Annotated[int | None, Query(alias="groupId")] = None,
    no_group: Annotated[bool, Query(alias="noGroup")] = False,
    mine: bool = False,
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> PrayerCountsSchema:
    counts = request_counts(
        db, ctx.viewer, _filters(group_id, no_group, mine, q), cutoff=_cutoff(church_today())
    )
    return PrayerCountsSchema(
        praying=counts["praying"],
        answered=counts["answered"],
        needs_update=counts["needsUpdate"],
        all=counts["all"],
    )


@router.post(
    "/prayer-requests",
    name="create_prayer_request",
    description="Add a prayer request with no report; the caller's member is its author",
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_view, _can_create],
)
def post_prayer_request(
    body: PrayerRequestCreateSchema, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerRequestDetailSchema:
    linked_member(ctx)
    today = church_today()
    try:
        request = create_request(
            db,
            ctx.viewer,
            NewPrayerRequest(
                small_group_id=body.small_group_id,
                requested_on=body.requested_on,
                segments=segment_inputs(body.segments),
                others=body.others,
                visibility=body.visibility,
            ),
            today=today,
        )
        loaded = load_visible(db, ctx.viewer, request.id)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return detail_schema(db, ctx, _one(db, loaded, today))


@router.get(
    "/prayer-requests/{request_id}",
    name="get_prayer_request",
    description="A request with its stream and its source report (when the caller can open it)",
    dependencies=[_can_view],
)
def get_prayer_request(
    request_id: int, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerRequestDetailSchema:
    try:
        loaded = load_visible(db, ctx.viewer, request_id)
    except PrayerNotFoundError as exc:
        raise http_error(exc) from exc
    return detail_schema(db, ctx, _one(db, loaded, church_today()))


@router.patch(
    "/prayer-requests/{request_id}",
    name="update_prayer_request",
    description="Text and tags (only with no linked report), Others, visibility and requestedOn",
    dependencies=[_can_view, _can_update],
)
def patch_prayer_request(
    request_id: int, body: PrayerRequestPatchSchema, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerRequestDetailSchema:
    linked_member(ctx, _LINK_TO_CHANGE)
    today = church_today()
    changes: dict[str, object] = {}
    sent = body.model_fields_set
    if "segments" in sent and body.segments is not None:
        changes["segments"] = segment_inputs(body.segments)
    if "others" in sent:
        changes["others"] = body.others
    if "visibility" in sent:
        changes["visibility"] = body.visibility
    if "requested_on" in sent:
        changes["requested_on"] = body.requested_on
    try:
        loaded = update_request(db, ctx.viewer, request_id, changes, today=today)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return detail_schema(db, ctx, _one(db, loaded, today))


@router.post(
    "/prayer-requests/{request_id}/status",
    name="change_prayer_request_status",
    description=(
        "Answered (answerKind, answer, answeredOn), no longer needed (note) or pray again (note); "
        "422 answer / answered_on"
    ),
    dependencies=[_can_view, _can_update],
)
def post_prayer_request_status(
    request_id: int, body: PrayerStatusBodySchema, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerRequestDetailSchema:
    linked_member(ctx, _LINK_TO_CHANGE)
    today = church_today()
    try:
        loaded = change_status(
            db,
            ctx.viewer,
            request_id,
            StatusChange(
                status=body.status,
                answer_kind=body.answer_kind,
                answer=body.answer,
                answered_on=body.answered_on,
                note=body.note,
            ),
            today=today,
        )
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return detail_schema(db, ctx, _one(db, loaded, today))


@router.post(
    "/prayer-requests/{request_id}/prayed",
    name="pray_again_for_prayer_request",
    description="Still praying at this report's meeting: once per report, a second press changes nothing",
    dependencies=[_can_view, _can_update],
)
def post_prayer_request_prayed(
    request_id: int, body: PrayerPrayedBodySchema, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerRequestDetailSchema:
    linked_member(ctx, _LINK_TO_CHANGE)
    scope = ctx.group_scope
    report = get_report(db, body.report_id, None)
    if scope is None or report is None or not report_visible_to(report, scope, draft_viewer(db, scope)):
        raise HTTPException(status_code=404, detail=f"Small group report with ID {body.report_id} not found.")
    today = church_today()
    try:
        loaded = still_praying(db, ctx.viewer, request_id, report)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return detail_schema(db, ctx, _one(db, loaded, today))


@router.post(
    "/prayer-requests/{request_id}/updates",
    name="add_prayer_request_update",
    description="A dated plain-text note on the request, newest first",
    status_code=status.HTTP_201_CREATED,
    dependencies=[_can_view, _can_update],
)
def post_prayer_request_update(
    request_id: int, body: PrayerUpdateBodySchema, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerStreamItemSchema:
    linked_member(ctx, _LINK_TO_CHANGE)
    try:
        update = add_note(db, ctx.viewer, request_id, body.text)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return stream_schemas(ctx, [update])[0]


@router.patch(
    "/prayer-request-updates/{update_id}",
    name="edit_prayer_request_update",
    description="Edit your own note (sets editedAt); events are never edited",
    dependencies=[_can_view, _can_update],
)
def patch_prayer_request_update(
    update_id: int, body: PrayerUpdateBodySchema, db: MembersSessionDep, ctx: PrayerContextDep
) -> PrayerStreamItemSchema:
    try:
        update = edit_note(db, ctx.viewer, update_id, body.text)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return stream_schemas(ctx, [update])[0]


@router.delete(
    "/prayer-request-updates/{update_id}",
    name="delete_prayer_request_update",
    description="Delete your own note",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_view, _can_update],
)
def delete_prayer_request_update(update_id: int, db: MembersSessionDep, ctx: PrayerContextDep) -> Response:
    try:
        delete_note(db, ctx.viewer, update_id)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/small-groups/{small_group_id}/prayer-requests/open",
    name="list_open_prayer_requests",
    description="The report form's Still praying for list: the group's praying requests the caller can see",
    dependencies=[_can_view],
)
def get_open_prayer_requests(
    small_group_id: int,
    db: MembersSessionDep,
    ctx: PrayerContextDep,
    report_id: Annotated[int | None, Query(alias="reportId")] = None,
) -> PrayerOpenListSchema:
    if ctx.group_scope is None or not ctx.group_scope.includes(small_group_id):
        raise HTTPException(status_code=404, detail=f"Small group with ID {small_group_id} not found.")
    found, prayed = open_requests(db, ctx.viewer, small_group_id, report_id=report_id)
    rows = build_rows(db, found, _cutoff(church_today()))
    return PrayerOpenListSchema(
        items=[
            PrayerOpenRowSchema(**schema.model_dump(), prayed_on_this_report=schema.id in prayed)
            for schema in row_schemas(db, ctx, rows)
        ]
    )


@router.delete(
    "/prayer-requests/{request_id}",
    name="delete_prayer_request",
    description="Delete a request with no report, with its updates (its author or prayerRequest: all)",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_view, _can_update],
)
def delete_prayer_request(request_id: int, db: MembersSessionDep, ctx: PrayerContextDep) -> Response:
    try:
        delete_request(db, ctx.viewer, request_id)
    except _DOMAIN_ERRORS as exc:
        raise http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
