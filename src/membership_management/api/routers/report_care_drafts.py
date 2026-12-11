"""Care log entries queued from a draft report's attendance rows (care spec rules 65-68).

Every route is the writer's own: someone else's draft id is a plain 404, and a report the caller can't see
as a draft doesn't exist for them. Submitting the report creates the entries (`submit_small_group_report`).
"""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select

from membership_management.api.access import draft_viewer, report_visible_to, viewable_people
from membership_management.api.care_access import CareContext, CareContextDep
from membership_management.api.care_log import ensure_sharing_enabled, entry_schemas, meeting_mode_from_api
from membership_management.api.church_time import church_now, church_today
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, require_permission
from membership_management.api.rate_limit import default_user_rate_limit
from membership_management.api.schemas.care_log import (
    CareLogEntrySchema,
    CareLogParticipantSchema,
    CareLogPersonSchema,
    CarePersonRefSchema,
    ReportCareDraftCreateSchema,
    ReportCareDraftFieldsSchema,
    ReportCareDraftSchema,
)
from membership_management.api.tenant import get_church_context
from membership_management.data.care.models import ReportCareDraft
from membership_management.data.care.report_drafts import (
    DraftGoneError,
    ReportSubmittedError,
    RowNotOnReportError,
    TooManyQueuedError,
    delete_draft,
    fields_of_payload,
    queue_draft,
    queued_by,
    row_of,
)
from membership_management.data.care.results import CareLogFields
from membership_management.data.care.services import (
    CareLogInvalidError,
    PersonNotFoundError,
    entries_of_report,
)
from membership_management.data.members.models import Member
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.models import ReportStatus, SmallGroupReport
from membership_management.data.small_groups.queries import people_query
from membership_management.data.small_groups.results import PersonKey, TaggedPersonRow, person_key
from membership_management.data.small_groups.services import ReportGoneError, get_report

router = APIRouter(
    prefix="/small-group-reports/{report_id}/care-drafts",
    tags=["report-care-drafts"],
    dependencies=[
        Depends(get_current_claims),
        Depends(get_church_context),
        Depends(default_user_rate_limit),
        Depends(require_permission("careLog", "create")),
    ],
)


def _report_or_404(db: MembersSessionDep, report_id: int, ctx: CareContext) -> SmallGroupReport:
    """The report when the caller may see it (a draft only for its leaders and starter, `can_see_draft`)."""
    scope = ctx.group_scope
    report = get_report(db, report_id, None) if scope is not None else None
    if scope is None or report is None or not report_visible_to(report, scope, draft_viewer(db, scope)):
        raise HTTPException(status_code=404, detail=f"Small group report with ID {report_id} not found.")
    return report


def _draft_report_or_404(db: MembersSessionDep, report_id: int, ctx: CareContext) -> SmallGroupReport:
    """For the writes: the report as above, and 409 `submitted` once it isn't a draft."""
    report = _report_or_404(db, report_id, ctx)
    if report.status != ReportStatus.DRAFT:
        raise _http_error(ReportSubmittedError())
    return report


def _linked(member: Member | None) -> Member:
    if member is None:
        raise CodedHTTPError(409, "Link your account to a member to log care.", "link")
    return member


def _person_ref(ref: CarePersonRefSchema, code: str, message: str) -> PersonKey:
    if (ref.member_id is None) == (ref.guest_id is None):
        raise CareLogInvalidError(code, message)
    return ("member", ref.member_id) if ref.member_id is not None else ("guest", ref.guest_id or 0)


def _fields(body: ReportCareDraftFieldsSchema) -> CareLogFields:
    if body.care_case_id is not None:
        raise CareLogInvalidError("care_case", "A queued entry can't go inside a care.")
    return CareLogFields(
        kind=body.kind,
        status=body.status,
        meeting_mode=meeting_mode_from_api(body.meeting_mode),
        occurred_on=body.occurred_on,
        occurred_at_time=body.occurred_at_time,
        text=body.text,
        heard_from=body.heard_from,
        others=body.others,
        visibility=body.visibility,
        people=[
            _person_ref(p, "people", "Each person is a member or a guest, not both.") for p in body.people
        ],
        participants=body.participants,
    )


def _share_message(body: ReportCareDraftFieldsSchema) -> str | None:
    """Care-sharing rule 22: the message sent when the report is submitted, only with `shareWithElders`
    (else 422 `share_message`); nothing left after trimming is none."""
    message = body.share_message or None
    if message is not None and not body.share_with_elders:
        raise CodedHTTPError(422, "A message goes with sharing: send `shareWithElders` too.", "share_message")
    return message


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, CareLogInvalidError):
        return CodedHTTPError(422, exc.message, exc.code)
    if isinstance(exc, PersonNotFoundError):
        return HTTPException(status_code=404, detail="Person not found.")
    if isinstance(exc, ReportGoneError):
        return HTTPException(status_code=404, detail="Small group report not found.")
    if isinstance(exc, DraftGoneError):
        return HTTPException(status_code=404, detail="Care draft not found.")
    if isinstance(exc, ReportSubmittedError):
        return CodedHTTPError(409, "This report is already submitted.", "submitted")
    if isinstance(exc, RowNotOnReportError):
        return CodedHTTPError(422, "That row isn't on this report's attendance list.", "row")
    if isinstance(exc, TooManyQueuedError):
        return CodedHTTPError(422, "At most 20 entries can be queued on one report.", "too_many")
    raise exc


def draft_schemas(
    db: MembersSessionDep, ctx: CareContext, drafts: list[ReportCareDraft]
) -> list[ReportCareDraftSchema]:
    """The writer's drafts with names looked up once for all of them."""
    fields = [fields_of_payload(d.payload) for d in drafts]
    people = {person for f in fields for person in f.people}
    member_ids = frozenset(i for kind, i in people if kind == "member")
    guest_ids = frozenset(i for kind, i in people if kind == "guest")
    names: dict[PersonKey, str] = {}
    if people:
        names = {
            (r.kind, r.id): r.name for r in all_as(db, people_query(member_ids, guest_ids), TaggedPersonRow)
        }
    participant_ids = {m for f in fields for m in f.participants}
    participant_names = (
        {i: n for i, n in db.execute(select(Member.id, Member.name).where(Member.id.in_(participant_ids)))}
        if participant_ids
        else {}
    )
    viewable = viewable_people(db, ctx.claims, people, ctx.member_scope, ctx.guest_scope)
    schemas: list[ReportCareDraftSchema] = []
    for draft, f in zip(drafts, fields, strict=True):
        row = row_of(draft)
        schemas.append(
            ReportCareDraftSchema(
                id=draft.id,
                row={"memberId": row[1]} if row[0] == "member" else {"guestId": row[1]},
                kind=f.kind,
                status=f.status,
                meeting_mode=draft.payload.get("meetingMode"),
                occurred_on=f.occurred_on,
                occurred_at_time=f.occurred_at_time,
                text=f.text,
                heard_from=f.heard_from,
                others=f.others,
                visibility=f.visibility,
                people=[
                    CareLogPersonSchema(
                        member_id=i if kind == "member" else None,
                        guest_id=i if kind == "guest" else None,
                        name=names.get(person_key_of(kind, i), ""),
                        viewable=person_key_of(kind, i) in viewable,
                    )
                    for kind, i in f.people
                ],
                participants=[
                    CareLogParticipantSchema(member_id=m, name=participant_names.get(m, ""))
                    for m in f.participants
                ],
                share_with_elders=draft.share_with_elders,
                share_message=draft.share_message,
                created_at=draft.created_at,
                updated_at=draft.updated_at,
            )
        )
    return schemas


def person_key_of(kind: str, person_id: int) -> PersonKey:
    return person_key(person_id if kind == "member" else None, person_id if kind == "guest" else None)


@router.get(
    "",
    name="list_report_care_drafts",
    description="The caller's own queued care entries on a draft report, oldest first",
)
def get_care_drafts(
    report_id: int, db: MembersSessionDep, ctx: CareContextDep
) -> list[ReportCareDraftSchema]:
    _linked(ctx.member)
    report = _report_or_404(db, report_id, ctx)
    return draft_schemas(db, ctx, queued_by(db, report.id, ctx.claims.sub))


@router.post(
    "",
    name="create_report_care_draft",
    description="Queue a care log entry from an attendance row; submitting the report creates it",
    status_code=status.HTTP_201_CREATED,
)
def post_care_draft(
    report_id: int,
    body: ReportCareDraftCreateSchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
) -> ReportCareDraftSchema:
    author = _linked(ctx.member)
    share_message = _share_message(body)
    if body.share_with_elders:
        ensure_sharing_enabled()
    report = _draft_report_or_404(db, report_id, ctx)
    try:
        row = _person_ref(body.row, "row", "A row is a member or a guest, not both.")
        draft = queue_draft(
            db,
            report,
            user_id=ctx.claims.sub,
            member_id=author.id,
            perms=ctx.claims.perms,
            fields=_fields(body),
            row=row,
            draft_id=None,
            viewer=ctx.viewer,
            today=church_today(),
            share_with_elders=body.share_with_elders,
            share_message=share_message,
        )
    except (
        CareLogInvalidError,
        PersonNotFoundError,
        ReportSubmittedError,
        ReportGoneError,
        RowNotOnReportError,
        TooManyQueuedError,
    ) as exc:
        raise _http_error(exc) from exc
    return draft_schemas(db, ctx, [draft])[0]


@router.patch(
    "/{draft_id}",
    name="update_report_care_draft",
    description="Replace a queued entry's fields (not its row)",
)
def patch_care_draft(
    report_id: int,
    draft_id: int,
    body: ReportCareDraftFieldsSchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
) -> ReportCareDraftSchema:
    author = _linked(ctx.member)
    share_message = _share_message(body)
    if body.share_with_elders:
        ensure_sharing_enabled()
    report = _draft_report_or_404(db, report_id, ctx)
    try:
        draft = queue_draft(
            db,
            report,
            user_id=ctx.claims.sub,
            member_id=author.id,
            perms=ctx.claims.perms,
            fields=_fields(body),
            row=None,
            draft_id=draft_id,
            viewer=ctx.viewer,
            today=church_today(),
            share_with_elders=body.share_with_elders,
            share_message=share_message,
        )
    except (
        CareLogInvalidError,
        PersonNotFoundError,
        ReportSubmittedError,
        DraftGoneError,
        ReportGoneError,
    ) as exc:
        raise _http_error(exc) from exc
    return draft_schemas(db, ctx, [draft])[0]


@router.delete(
    "/{draft_id}",
    name="delete_report_care_draft",
    description="Remove a queued entry",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_care_draft(report_id: int, draft_id: int, db: MembersSessionDep, ctx: CareContextDep) -> Response:
    _linked(ctx.member)
    report = _draft_report_or_404(db, report_id, ctx)
    try:
        delete_draft(db, report, draft_id=draft_id, user_id=ctx.claims.sub)
    except (ReportSubmittedError, DraftGoneError, ReportGoneError) as exc:
        raise _http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Not under the drafts' prefix, and `careLog: view` rather than `create`.
report_care_log_router = APIRouter(
    tags=["care-log"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)


@report_care_log_router.get(
    "/small-group-reports/{report_id}/care-log",
    name="list_report_care_log_entries",
    description="The care log entries that came from a submitted report, as far as the caller sees them",
    dependencies=[
        Depends(require_permission("careLog", "view")),
        Depends(require_permission("smallGroupReports", "view")),
    ],
)
def get_report_care_log(
    report_id: int, db: MembersSessionDep, ctx: CareContextDep
) -> list[CareLogEntrySchema]:
    report = _report_or_404(db, report_id, ctx)
    if report.status != ReportStatus.SUBMITTED:
        # A draft's entries are queued ones, the writer's own; there is nothing to list yet.
        raise HTTPException(status_code=404, detail=f"Small group report with ID {report_id} not found.")
    return entry_schemas(db, ctx, entries_of_report(db, ctx.viewer, report.id), now=church_now())
