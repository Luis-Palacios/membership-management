from collections.abc import Mapping
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session

from membership_management.api.access import (
    GuestScope,
    GuestScopeDep,
    MemberScope,
    MemberScopeDep,
    SmallGroupScope,
    SmallGroupScopeDep,
    comment_side,
    conversation_group_ids,
    draft_viewer,
    leads_group,
    report_visible_to,
    sees_all_observations,
)
from membership_management.api.care_access import viewer_of_writer
from membership_management.api.church_time import church_today
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import (
    AuthClaims,
    CurrentClaimsDep,
    get_current_claims,
    has_permission,
    require_permission,
)
from membership_management.api.prayer_access import prayer_viewer
from membership_management.api.prayer_requests import request_refs
from membership_management.api.rate_limit import default_user_rate_limit, rate_limit
from membership_management.api.report_items import (
    prayer_request_links,
    sections_input,
    sections_schema,
    viewable_tagged,
)
from membership_management.api.schemas.person import PersonSchema
from membership_management.api.schemas.prayer_ref import PrayerRequestRefSchema
from membership_management.api.schemas.small_group_reports import (
    DraftItemSchema,
    ExistingReportSchema,
    FiledReportItemSchema,
    HeldReportBodySchema,
    HiddenDraftSchema,
    NoMeetingWeekBodySchema,
    NoMeetingWeekMarkSchema,
    NoMeetingWeekReasonBodySchema,
    NoMeetingWeekSchema,
    NoMeetingWeekSkippedSchema,
    NotFiledItemSchema,
    NotHeldReportBodySchema,
    RecentMeetingSchema,
    ReportAttendanceSchema,
    ReportBodySchema,
    ReportCountsSchema,
    ReportDetailSchema,
    ReportGroupSchema,
    ReportListGroupSchema,
    ReportListSchema,
    ReportPermissionsSchema,
    ReportPersonSchema,
    ReportRosterGroupSchema,
    ReportRosterPersonSchema,
    ReportRosterSchema,
    ReportSharedEntrySchema,
    ReportSharedSchema,
    ReportStarterNameSchema,
    ReportStillToReportSchema,
    ReportSubmitBodySchema,
    ReportSubmittedSchema,
    ReportSummaryItemSchema,
    ReportTotalsSchema,
    ReportWeekSchema,
    SharedConversationSchema,
    SharedSmallGroupSchema,
    SummaryDraftSchema,
    SummaryGroupSchema,
    SummaryLastReportSchema,
    TagSearchGroupSchema,
    TagSearchRowSchema,
    WeekGroupSchema,
    WeekLeaderSchema,
    WeekReportSchema,
    WeekSmallGroupSchema,
)
from membership_management.api.tenant import get_church_context
from membership_management.data.care.case_services import unlink_report_sources
from membership_management.data.care.report_drafts import (
    QueuedEntryFailure,
    SharingDisabledAtSubmitError,
    create_queued_entries,
    queue_writers,
)
from membership_management.data.prayer.errors import PrayerInvalidError
from membership_management.data.small_groups.conversation_services import get_section_conversations
from membership_management.data.small_groups.models import SmallGroup, SmallGroupReport
from membership_management.data.small_groups.results import (
    AttendanceInput,
    DraftRow,
    ExistingReport,
    NoMeetingWeekRow,
    NotFiledMeeting,
    PersonKey,
    ReportDetail,
    ReportInput,
)
from membership_management.data.small_groups.services import (
    AttendanceMismatchError,
    DraftInProgressError,
    FutureMeetingDateError,
    FutureWeekError,
    InactiveTagError,
    MemberRequiredToSubmitError,
    NoMeetingWeekNotFoundError,
    NotGroupLeaderOnDateError,
    ReportAlreadyExistsError,
    ReportAlreadySubmittedError,
    ReportGoneError,
    ReportIncompleteError,
    ReportItemsLimitError,
    ReportItemTooLongError,
    ReportKindChangeError,
    ReportListStatus,
    ReportVersionConflictError,
    SmallGroupClosedError,
    UnknownTagError,
    build_report_detail,
    church_sunday,
    create_report,
    delete_no_meeting_week,
    delete_report,
    get_report,
    get_report_roster,
    get_report_shared,
    get_report_summary,
    get_report_week,
    get_small_group,
    list_reports,
    mark_no_meeting_week,
    search_taggable_people,
    submit_report,
    update_no_meeting_week_reason,
    update_report,
)
from membership_management.worker.fast_path import run_fast_path

# No prefix: report routes live under both /small-groups/{id}/... and /small-group-reports.
router = APIRouter(
    tags=["small-group-reports"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)


# Default list window: the last six weeks.
DEFAULT_LIST_DAYS = 42

DUPLICATE_REPORT_DETAIL = "There's already a report for this group on that date."


class DuplicateReportHTTPError(HTTPException):
    """409 whose body also names the existing report (`existingReportId`); see its handler in `main.py`."""

    def __init__(self, existing_report_id: int, existing_report_held: bool) -> None:
        super().__init__(status_code=409, detail=DUPLICATE_REPORT_DETAIL)
        self.existing_report_id = existing_report_id
        self.existing_report_held = existing_report_held


def _small_group_or_404(db: MembersSessionDep, small_group_id: int, scope: SmallGroupScope) -> SmallGroup:
    """404 for a missing group and for one outside the scope, with the same message."""
    small_group = get_small_group(db, small_group_id) if scope.includes(small_group_id) else None
    if small_group is None:
        raise HTTPException(status_code=404, detail=f"Small group with ID {small_group_id} not found.")
    return small_group


def _report_not_found(report_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Small group report with ID {report_id} not found.")


def _report_or_404(db: MembersSessionDep, report_id: int, scope: SmallGroupScope) -> SmallGroupReport:
    """404 for a missing report and for one the caller can't see: a draft doesn't exist for them."""
    report = get_report(db, report_id, None)
    if report is None or not report_visible_to(report, scope, draft_viewer(db, scope)):
        raise _report_not_found(report_id)
    return report


def _http_error(exc: Exception) -> HTTPException:
    """Map a report domain error to its HTTP error (the staff app matches on status and `detail`)."""
    if isinstance(exc, ReportAlreadyExistsError):
        return DuplicateReportHTTPError(exc.existing_id, exc.existing_held)
    if isinstance(exc, ReportVersionConflictError):
        return CodedHTTPError(
            409,
            "The report changed since you opened it.",
            "report_version_conflict",
            version=exc.version,
            lastEditedBy=(
                {"memberId": exc.changed_by_member_id, "name": exc.changed_by_name}
                if exc.changed_by_member_id is not None
                else None
            ),
            lastEditedAt=exc.changed_at.isoformat() if exc.changed_at is not None else None,
        )
    if isinstance(exc, DraftInProgressError):
        return CodedHTTPError(
            409,
            "A draft is in progress for this date.",
            "draft_in_progress",
            startedBy={"name": exc.started_by_name},
        )
    if isinstance(exc, ReportAlreadySubmittedError):
        return HTTPException(status_code=409, detail="This report is already submitted.")
    if isinstance(exc, ReportIncompleteError):
        return HTTPException(
            status_code=422, detail="The report is incomplete: every person needs both answers."
        )
    if isinstance(exc, MemberRequiredToSubmitError):
        return HTTPException(status_code=409, detail="Link your account to a member to submit reports.")
    if isinstance(exc, SmallGroupClosedError):
        return HTTPException(status_code=409, detail="This small group is closed.")
    if isinstance(exc, FutureMeetingDateError):
        return HTTPException(status_code=422, detail="The meeting date can't be in the future.")
    if isinstance(exc, FutureWeekError):
        return HTTPException(status_code=422, detail="The week can't be in the future.")
    if isinstance(exc, AttendanceMismatchError):
        return HTTPException(
            status_code=422, detail="The attendance doesn't match the group's members on that date."
        )
    if isinstance(exc, NotGroupLeaderOnDateError):
        return HTTPException(status_code=422, detail="You didn't lead this group on that date.")
    if isinstance(exc, ReportKindChangeError):
        return HTTPException(
            status_code=422,
            detail="A report can't change between a meeting and a no meeting. Delete it and add the other.",
        )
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
        # Prayer requests rules 9 and 10: a `prayerRequestId` that isn't this report's (422 `prayer_request`).
        return CodedHTTPError(422, exc.message, exc.code)
    if isinstance(exc, NoMeetingWeekNotFoundError):
        return HTTPException(status_code=404, detail=f"No meeting week with ID {exc.week_id} not found.")
    raise exc


def _can_write_reports(claims: CurrentClaimsDep) -> None:
    """`smallGroupReports: create` or `update`: either is enough to tag (report tags rule 6)."""
    if not (
        has_permission(claims, "smallGroupReports", "create")
        or has_permission(claims, "smallGroupReports", "update")
    ):
        raise HTTPException(status_code=403, detail="You don't have permission to do this.")


# The item errors a create or edit can raise (report tags rules 3 and 7).
_ITEM_ERRORS = (
    ReportItemsLimitError,
    ReportItemTooLongError,
    UnknownTagError,
    InactiveTagError,
    PrayerInvalidError,
)


@router.get(
    "/small-groups/{small_group_id}/report-roster",
    name="get_small_group_report_roster",
    description="Who goes in a report for a meeting date, plus the church Sunday and any existing report",
    dependencies=[Depends(require_permission("smallGroupReports", "view"))],
)
def get_report_roster_for_date(
    small_group_id: int,
    meeting_date: Annotated[date, Query(alias="date")],
    db: MembersSessionDep,
    scope: SmallGroupScopeDep,
) -> ReportRosterSchema:
    small_group = _small_group_or_404(db, small_group_id, scope)
    try:
        roster = get_report_roster(
            db, small_group, meeting_date, today=church_today(), viewer=draft_viewer(db, scope)
        )
    except (SmallGroupClosedError, FutureMeetingDateError) as exc:
        raise _http_error(exc) from exc
    return ReportRosterSchema(
        small_group=ReportRosterGroupSchema(
            id=small_group.id,
            name=small_group.name,
            audience=small_group.audience,
            meeting_address=small_group.meeting_address,
            meeting_day=small_group.meeting_day,
            closed_at=small_group.closed_at,
        ),
        meeting_date=meeting_date,
        church_sunday=church_sunday(meeting_date),
        existing_report=_existing_report_schema(roster.existing),
        people=[
            ReportRosterPersonSchema(
                person=_person(p.member_id, p.guest_id, p.name),
                name=p.name,
                role=p.role,
                joined_at=p.joined_at,
                missed_streak=p.missed_streak,
            )
            for p in roster.people
        ],
    )


@router.get(
    "/small-groups/{small_group_id}/tag-search",
    name="search_small_group_taggable_people",
    description="Active members and guests church-wide to tag in this group's reports, this group's first",
    dependencies=[Depends(_can_write_reports)],
)
def get_tag_search(
    small_group_id: int,
    db: MembersSessionDep,
    scope: SmallGroupScopeDep,
    q: Annotated[str, Query(max_length=100)] = "",
) -> list[TagSearchRowSchema]:
    small_group = _small_group_or_404(db, small_group_id, scope)
    return [
        TagSearchRowSchema(
            person=PersonSchema(type=row.person[0], id=row.person[1], name=row.name),
            in_this_group=row.in_this_group,
            groups=[
                TagSearchGroupSchema(id=g.id, name=g.name, audience=g.audience, role=g.role)
                for g in row.groups
            ],
            phone_last4=row.phone_last4,
        )
        for row in search_taggable_people(db, small_group, q)
    ]


def _existing_report_schema(
    existing: ExistingReport | None,
) -> ExistingReportSchema | HiddenDraftSchema | None:
    if existing is None:
        return None
    if existing.id is None or existing.held is None or existing.version is None:
        return HiddenDraftSchema(started_by=ReportStarterNameSchema(name=existing.started_by_name or ""))
    return ExistingReportSchema(
        id=existing.id, status=existing.status, held=existing.held, version=existing.version
    )


def _person(member_id: int | None, guest_id: int | None, name: str) -> PersonSchema:
    if member_id is not None:
        return PersonSchema(type="member", id=member_id, name=name)
    if guest_id is not None:
        return PersonSchema(type="guest", id=guest_id, name=name)
    raise ValueError("a row needs a member or a guest")


def _to_input(body: HeldReportBodySchema | NotHeldReportBodySchema) -> ReportInput:
    if isinstance(body, NotHeldReportBodySchema):
        return ReportInput(
            meeting_date=body.meeting_date,
            address=None,
            attendances=[],
            held=False,
            not_held_reason=body.not_held_reason,
            replaces_draft=body.replaces_draft,
        )
    return ReportInput(
        meeting_date=body.meeting_date,
        address=body.address,
        attendances=[
            AttendanceInput(a.member_id, a.guest_id, a.attended_group, a.attended_church, a.observation)
            for a in body.attendances
        ],
        replaces_no_meeting=body.replaces_no_meeting,
        sections=sections_input(body.sections),
        prayer_request_links=prayer_request_links(body.sections),
        status=body.status,
    )


def _no_meeting_week_schema(week: NoMeetingWeekRow) -> NoMeetingWeekSchema:
    return NoMeetingWeekSchema(
        id=week.id,
        week_start=week.week_start,
        reason=week.reason,
        created_by=ReportPersonSchema(member_id=week.created_by_member_id, name=week.created_by_name),
        created_at=week.created_at,
        updated_at=week.updated_at,
        linked_count=week.linked_count,
    )


def _detail_schema(
    detail: ReportDetail,
    viewable: frozenset[PersonKey],
    refs: Mapping[int, PrayerRequestRefSchema],
    *,
    echo_prayer_request_ids: bool,
) -> ReportDetailSchema:
    """Map the service's detail. Observation keys are only passed when visible, so they stay unset
    (and are dropped by `response_model_exclude_unset`) when they aren't. `refs` are the prayer requests
    the caller can see; `echo_prayer_request_ids` is whether they can edit the report."""
    visible = detail.observations_visible
    open_group = detail.small_group_closed_at is None
    attendances = [
        ReportAttendanceSchema(
            person=_person(a.member_id, a.guest_id, a.name),
            name=a.name,
            role=a.role,
            joined_at=a.joined_at,
            attended_group=a.attended_group,
            attended_church=a.attended_church,
            missed_streak=a.missed_streak,
            **({"observation": a.observation} if visible else {}),
        )
        for a in detail.attendances
    ]
    totals: dict[str, int] = {
        "roster": len(attendances),
        "attended_group": sum(a.attended_group is True for a in detail.attendances),
        "attended_church": sum(a.attended_church is True for a in detail.attendances),
    }
    if visible:
        totals["observations"] = sum(a.observation is not None for a in detail.attendances)
    return ReportDetailSchema(
        id=detail.id,
        small_group=ReportGroupSchema(
            id=detail.small_group_id,
            name=detail.small_group_name,
            audience=detail.small_group_audience,
            meeting_address=detail.small_group_meeting_address,
            closed_at=detail.small_group_closed_at,
        ),
        meeting_date=detail.meeting_date,
        church_sunday=church_sunday(detail.meeting_date),
        held=detail.held,
        not_held_reason=detail.not_held_reason,
        no_meeting_week_id=detail.no_meeting_week_id,
        address=detail.address,
        sections=sections_schema(detail.items, viewable, refs, echo_ids=echo_prayer_request_ids),
        submitted_by=(
            ReportPersonSchema(member_id=detail.submitted_by_member_id, name=detail.submitted_by_name)
            if detail.submitted_by_member_id is not None and detail.submitted_by_name is not None
            else None
        ),
        submitted_at=detail.submitted_at,
        observations_visible=visible,
        attendances=attendances,
        totals=ReportTotalsSchema(**totals),
        permissions=ReportPermissionsSchema(can_edit=open_group, can_delete=open_group),
        conversation_count=detail.conversation_count,
        status=detail.status,
        version=detail.version,
        started_by=ReportPersonSchema(member_id=detail.started_by_member_id, name=detail.started_by_name),
        started_at=detail.started_at,
        last_edited_by=(
            ReportPersonSchema(member_id=detail.last_edited_by_member_id, name=detail.last_edited_by_name)
            if detail.last_edited_by_member_id is not None and detail.last_edited_by_name is not None
            else None
        ),
        last_edited_at=detail.last_edited_at,
    )


def _report_detail_or_404(
    db: MembersSessionDep,
    report_id: int,
    scope: SmallGroupScope,
    claims: AuthClaims,
    member_scope: MemberScope,
    guest_scope: GuestScope,
) -> ReportDetailSchema:
    """The report's detail as this caller may see it; 404 when missing, outside the scope or a draft they
    can't see."""
    report = _report_or_404(db, report_id, scope)
    return _detail_of(db, report, scope, claims, member_scope, guest_scope)


def _detail_of(
    db: MembersSessionDep,
    report: SmallGroupReport,
    scope: SmallGroupScope,
    claims: AuthClaims,
    member_scope: MemberScope,
    guest_scope: GuestScope,
) -> ReportDetailSchema:
    detail = build_report_detail(
        db,
        report,
        sees_all_observations=sees_all_observations(claims),
        leads_group=leads_group(scope, report.small_group_id),
    )
    refs = request_refs(
        db, prayer_viewer(db, claims, scope.member_id), (i.prayer_request_id for i in detail.items)
    )
    return _detail_schema(
        detail,
        viewable_tagged(db, claims, detail.items, member_scope, guest_scope),
        refs,
        echo_prayer_request_ids=detail.small_group_closed_at is None
        and has_permission(claims, "smallGroupReports", "update"),
    )


# Declared before `/small-group-reports/{report_id}` so "summary" is never read as a report id.
@router.get(
    "/small-group-reports",
    name="list_small_group_reports",
    description="Filed reports, not-filed meetings and drafts the caller sees, newest first, with counts",
    dependencies=[Depends(require_permission("smallGroupReports", "view"))],
)
def get_small_group_reports(
    db: MembersSessionDep,
    scope: SmallGroupScopeDep,
    small_group_id: Annotated[int | None, Query(alias="smallGroupId")] = None,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    status_filter: Annotated[ReportListStatus, Query(alias="status")] = "all",
    q: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 25,
) -> ReportListSchema:
    today = church_today()
    result = list_reports(
        db,
        only_group_ids=None if scope.full else scope.group_ids,
        small_group_id=small_group_id,
        from_date=from_date if from_date is not None else today - timedelta(days=DEFAULT_LIST_DAYS),
        to_date=to_date if to_date is not None else today,
        status=status_filter,
        q=q,
        page=page,
        page_size=page_size,
        today=today,
        viewer=draft_viewer(db, scope),
    )
    items: list[FiledReportItemSchema | NotFiledItemSchema | DraftItemSchema] = []
    for item in result.items:
        group = ReportListGroupSchema(
            id=item.small_group_id,
            name=item.small_group_name,
            audience=item.small_group_audience,
            closed_at=item.small_group_closed_at,
        )
        if isinstance(item, NotFiledMeeting):
            items.append(
                NotFiledItemSchema(
                    small_group=group,
                    meeting_date=item.meeting_date,
                    has_draft=item.has_draft,
                    draft_started_by=(
                        ReportStarterNameSchema(name=item.draft_started_by_name)
                        if item.draft_started_by_name is not None
                        else None
                    ),
                )
            )
        elif isinstance(item, DraftRow):
            items.append(
                DraftItemSchema(
                    id=item.id,
                    small_group=group,
                    meeting_date=item.meeting_date,
                    started_by=ReportPersonSchema(
                        member_id=item.started_by_member_id, name=item.started_by_name
                    ),
                    answered_count=item.answered_count,
                    roster_count=item.roster_count,
                    last_saved_at=item.last_saved_at,
                )
            )
        else:
            items.append(
                FiledReportItemSchema(
                    id=item.id,
                    small_group=group,
                    meeting_date=item.meeting_date,
                    submitted_by=ReportPersonSchema(
                        member_id=item.submitted_by_member_id, name=item.submitted_by_name
                    ),
                    submitted_at=item.submitted_at,
                    roster_count=item.roster_count,
                    attended_group_count=item.attended_group_count,
                    attended_church_count=item.attended_church_count,
                    held=item.held,
                    not_held_reason=item.not_held_reason,
                    no_meeting_week_id=item.no_meeting_week_id,
                )
            )
    return ReportListSchema(
        items=items,
        counts=ReportCountsSchema(
            all=result.counts.all,
            filed=result.counts.filed,
            not_held=result.counts.not_held,
            not_filed=result.counts.not_filed,
            draft=result.counts.draft,
        ),
        total=result.total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/small-group-reports/summary",
    name="get_small_group_reports_summary",
    description="Per open group in scope: the latest report and the meetings still without one",
    dependencies=[Depends(require_permission("smallGroupReports", "view"))],
)
def get_small_group_reports_summary(
    db: MembersSessionDep, scope: SmallGroupScopeDep
) -> list[ReportSummaryItemSchema]:
    summary = get_report_summary(
        db,
        only_group_ids=None if scope.full else scope.group_ids,
        member_id=scope.member_id,
        today=church_today(),
        viewer=draft_viewer(db, scope),
    )
    return [
        ReportSummaryItemSchema(
            small_group=SummaryGroupSchema(
                id=row.group.id,
                name=row.group.name,
                audience=row.group.audience,
                meeting_day=row.group.meeting_day,
                closed_at=row.group.closed_at,
            ),
            role=row.role,
            last_report=(
                SummaryLastReportSchema(
                    id=row.last_report.id,
                    meeting_date=row.last_report.meeting_date,
                    roster_count=row.last_report.roster_count,
                    attended_group_count=row.last_report.attended_group_count,
                    submitted_by=ReportPersonSchema(
                        member_id=row.last_report.submitted_by_member_id,
                        name=row.last_report.submitted_by_name,
                    ),
                )
                if row.last_report is not None
                else None
            ),
            not_filed_dates=row.not_filed_dates,
            has_leader=row.has_leader,
            recent_meetings=[
                RecentMeetingSchema(date=m.date, report_id=m.report_id, held=m.held)
                for m in row.recent_meetings
            ],
            draft=(
                SummaryDraftSchema(
                    id=row.draft.id,
                    meeting_date=row.draft.meeting_date,
                    answered_count=row.draft.answered_count,
                    roster_count=row.draft.roster_count,
                    last_saved_at=row.draft.last_saved_at,
                )
                if row.draft is not None
                else None
            ),
        )
        for row in summary
    ]


@router.get(
    "/small-group-reports/week",
    name="get_small_group_reports_week",
    description="Every open group's report status for a Sunday-to-Saturday week",
    dependencies=[
        Depends(require_permission("smallGroups", "all")),
        Depends(require_permission("smallGroupReports", "viewObservations")),
    ],
)
def get_small_group_reports_week(
    db: MembersSessionDep, week_date: Annotated[date | None, Query(alias="date")] = None
) -> ReportWeekSchema:
    today = church_today()
    try:
        week = get_report_week(db, day=week_date if week_date is not None else today, today=today)
    except FutureWeekError as exc:
        raise _http_error(exc) from exc
    return ReportWeekSchema(
        week_start=week.week_start,
        week_end=week.week_end,
        today=week.today,
        is_current_week=week.is_current_week,
        no_meeting_week=(
            _no_meeting_week_schema(week.no_meeting_week) if week.no_meeting_week is not None else None
        ),
        groups=[
            WeekGroupSchema(
                small_group=WeekSmallGroupSchema(
                    id=g.group.id,
                    name=g.group.name,
                    audience=g.group.audience,
                    meeting_day=g.group.meeting_day,
                ),
                leaders=[
                    WeekLeaderSchema(member_id=l.member_id, name=l.name, role=l.role) for l in g.leaders
                ],
                status=g.status,
                meeting_date=g.meeting_date,
                reports=[
                    WeekReportSchema(
                        id=r.id,
                        meeting_date=r.meeting_date,
                        roster_count=r.roster_count,
                        attended_group_count=r.attended_group_count,
                        attended_church_count=r.attended_church_count,
                        observation_count=r.observation_count,
                        held=r.held,
                        not_held_reason=r.not_held_reason,
                        no_meeting_week_id=r.no_meeting_week_id,
                        submitted_by=ReportPersonSchema(
                            member_id=r.submitted_by_member_id, name=r.submitted_by_name
                        ),
                    )
                    for r in g.reports
                ],
                has_draft=g.has_draft,
            )
            for g in week.groups
        ],
    )


@router.get(
    "/small-group-reports/shared",
    name="get_small_group_reports_shared",
    description="The week's prayer, praise and follow-up items of groups in scope, and who's still to report",
    dependencies=[Depends(require_permission("smallGroupReports", "view"))],
)
def get_small_group_reports_shared(
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member_scope: MemberScopeDep,
    guest_scope: GuestScopeDep,
    week_date: Annotated[date | None, Query(alias="date")] = None,
) -> ReportSharedSchema:
    today = church_today()
    try:
        shared = get_report_shared(
            db,
            day=week_date if week_date is not None else today,
            today=today,
            only_group_ids=None if scope.full else scope.group_ids,
        )
    except FutureWeekError as exc:
        raise _http_error(exc) from exc
    # Only reports whose conversations the caller may see (`conversation_group_ids`): today that's the
    # whole scope, but a full scope without `viewObservations` gets none.
    audience = conversation_group_ids(claims, scope)
    conversations = get_section_conversations(
        db,
        frozenset(e.report_id for e in shared.entries if audience is None or e.small_group_id in audience),
        claims.sub,
        comment_side(claims),
    )
    # Decided once for everyone tagged in the week, not per entry.
    viewable = viewable_tagged(
        db, claims, [i for e in shared.entries for i in e.items], member_scope, guest_scope
    )
    # Prayer requests rule 21: the pill only for requests the caller can see, decided once for the week.
    refs = request_refs(
        db,
        prayer_viewer(db, claims, scope.member_id),
        (i.prayer_request_id for e in shared.entries for i in e.items),
    )
    return ReportSharedSchema(
        week_start=shared.week_start,
        week_end=shared.week_end,
        today=shared.today,
        is_current_week=shared.is_current_week,
        entries=[
            ReportSharedEntrySchema(
                report_id=e.report_id,
                meeting_date=e.meeting_date,
                small_group=SharedSmallGroupSchema(
                    id=e.small_group_id, name=e.small_group_name, audience=e.small_group_audience
                ),
                leaders=[
                    WeekLeaderSchema(member_id=l.member_id, name=l.name, role=l.role) for l in e.leaders
                ],
                sections=sections_schema(e.items, viewable, refs),
                conversations={
                    section: SharedConversationSchema(
                        id=c.id,
                        status=c.status,
                        comment_count=c.comment_count,
                        unread=c.unread,
                        needs_my_reply=c.needs_my_reply,
                    )
                    for section, c in conversations.get(e.report_id, {}).items()
                },
            )
            for e in shared.entries
        ],
        still_to_report=[
            ReportStillToReportSchema(
                small_group=SharedSmallGroupSchema(
                    id=g.group.id, name=g.group.name, audience=g.group.audience
                ),
                status=g.status,
                meeting_date=g.meeting_date,
            )
            for g in shared.still_to_report
        ],
    )


@router.post(
    "/small-groups/{small_group_id}/reports",
    name="create_small_group_report",
    description="File the report of a meeting or start a draft of it; the caller's member is who started it",
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_unset=True,
    dependencies=[
        Depends(require_permission("smallGroupReports", "create")),
        Depends(rate_limit("20/minute", scope="create_small_group_report")),
    ],
)
def post_small_group_report(
    small_group_id: int,
    body: ReportBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
    member_scope: MemberScopeDep,
    guest_scope: GuestScopeDep,
    background_tasks: BackgroundTasks,
) -> ReportDetailSchema:
    small_group = _small_group_or_404(db, small_group_id, scope)
    try:
        if member is None:
            raise MemberRequiredToSubmitError
        report, event_id = create_report(
            db,
            small_group,
            _to_input(body),
            submitter_member_id=member.id,
            caller_is_scoped=not scope.full,
            viewer=draft_viewer(db, scope),
            today=church_today(),
        )
    except (
        MemberRequiredToSubmitError,
        SmallGroupClosedError,
        FutureMeetingDateError,
        ReportAlreadyExistsError,
        DraftInProgressError,
        AttendanceMismatchError,
        ReportIncompleteError,
        NotGroupLeaderOnDateError,
        *_ITEM_ERRORS,
    ) as exc:
        raise _http_error(exc) from exc
    if event_id is not None:
        # Report submitted emails, best-effort, after the response (same fast path as comments).
        background_tasks.add_task(run_fast_path, event_id)
    return _report_detail_or_404(db, report.id, scope, claims, member_scope, guest_scope)


@router.get(
    "/small-group-reports/{report_id}",
    name="get_small_group_report",
    description="A report with its attendance; observations only for viewObservations or the group's leaders",
    response_model_exclude_unset=True,
    dependencies=[Depends(require_permission("smallGroupReports", "view"))],
)
def get_small_group_report(
    report_id: int,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member_scope: MemberScopeDep,
    guest_scope: GuestScopeDep,
) -> ReportDetailSchema:
    return _report_detail_or_404(db, report_id, scope, claims, member_scope, guest_scope)


@router.patch(
    "/small-group-reports/{report_id}",
    name="update_small_group_report",
    description="Replace a report's content and attendance; the submitter and submission time never change",
    response_model_exclude_unset=True,
    dependencies=[
        Depends(require_permission("smallGroupReports", "update")),
        # Auto-save: one request per coalesced change while a leader fills in the report.
        Depends(rate_limit("120/minute", scope="update_small_group_report")),
    ],
)
def patch_small_group_report(
    report_id: int,
    body: ReportBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member_scope: MemberScopeDep,
    guest_scope: GuestScopeDep,
) -> ReportDetailSchema:
    if body.version is None:
        # Required on a save (report auto-save stage 6); the body schema is shared with create.
        raise RequestValidationError(
            [{"type": "missing", "loc": ("body", "version"), "msg": "Field required", "input": None}]
        )
    report = _report_or_404(db, report_id, scope)
    try:
        update_report(
            db,
            report,
            _to_input(body),
            version=body.version,
            editor_member_id=scope.member_id,
            viewer=draft_viewer(db, scope),
            sees_all_observations=sees_all_observations(claims),
            leads_group=leads_group(scope, report.small_group_id),
            today=church_today(),
        )
    except (
        SmallGroupClosedError,
        FutureMeetingDateError,
        ReportAlreadyExistsError,
        DraftInProgressError,
        ReportVersionConflictError,
        AttendanceMismatchError,
        ReportIncompleteError,
        ReportKindChangeError,
        *_ITEM_ERRORS,
    ) as exc:
        raise _http_error(exc) from exc
    except ReportGoneError as exc:
        raise _report_not_found(report_id) from exc
    return _report_detail_or_404(db, report_id, scope, claims, member_scope, guest_scope)


@router.post(
    "/small-group-reports/{report_id}/submit",
    name="submit_small_group_report",
    description="Submit a draft, one way: the caller's member becomes the submitter",
    response_model_exclude_unset=True,
    dependencies=[
        Depends(require_permission("smallGroupReports", "create")),
        Depends(rate_limit("20/minute", scope="submit_small_group_report")),
    ],
)
def post_submit_small_group_report(
    report_id: int,
    body: ReportSubmitBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member_scope: MemberScopeDep,
    guest_scope: GuestScopeDep,
    background_tasks: BackgroundTasks,
) -> ReportSubmittedSchema:
    report = _report_or_404(db, report_id, scope)
    created_by: list[str] = []  # the author (`sub`) of each entry created
    share_event_ids: list[int] = []
    comment_event_ids: list[int] = []

    def create_queued(session: Session, locked: SmallGroupReport) -> None:
        # Care spec rule 68: queued care entries become entries as their writers, in this transaction.
        # Their viewers are built here, after the report's lock (queue writes take it too, so the queue
        # can't change meanwhile), from each writer's stored perms and today's scopes: local queries only.
        viewers = {
            user_id: viewer_of_writer(session, user_id, member_id, perms)
            for user_id, member_id, perms in queue_writers(session, locked.id)
        }
        entries = create_queued_entries(
            session,
            locked,
            viewers,
            today=church_today(),
            drop_unreachable=body.drop_unreachable,
            share_event_ids=share_event_ids,
            comment_event_ids=comment_event_ids,
        )
        created_by.extend(entry.author_user_id for entry in entries)

    try:
        _report, event_id = submit_report(
            db,
            report,
            version=body.version,
            caller_member_id=scope.member_id,
            caller_is_scoped=not scope.full,
            before_submit=create_queued,
        )
    except SharingDisabledAtSubmitError as exc:
        raise CodedHTTPError(422, "Care log sharing is turned off.", "sharing_disabled") from exc
    except QueuedEntryFailure as exc:
        person_ref = {"memberId" if exc.person[0] == "member" else "guestId": exc.person[1]}
        raise CodedHTTPError(
            422,
            exc.detail,
            "care_draft",
            draftId=exc.draft_id,
            writer={"memberId": exc.writer_member_id, "name": exc.writer_name},
            person={**person_ref, "name": exc.person_name},
            reason=exc.reason,
            droppable=exc.droppable,
        ) from exc
    except (
        ReportAlreadySubmittedError,
        SmallGroupClosedError,
        ReportVersionConflictError,
        MemberRequiredToSubmitError,
        NotGroupLeaderOnDateError,
        AttendanceMismatchError,
        ReportIncompleteError,
    ) as exc:
        raise _http_error(exc) from exc
    except ReportGoneError as exc:
        raise _report_not_found(report_id) from exc
    if event_id is not None:
        # Report submitted emails, best-effort, after the response (same fast path as comments).
        background_tasks.add_task(run_fast_path, event_id)
    for share_event_id in [*share_event_ids, *comment_event_ids]:
        background_tasks.add_task(run_fast_path, share_event_id)
    # Not through the visibility check: someone who started the draft and no longer leads the group loses
    # sight of the report the moment it is submitted, and still gets back what they just submitted.
    detail = _detail_of(db, report, scope, claims, member_scope, guest_scope)
    # `model_construct` keeps which fields were set, so rule 9's omitted observation keys stay omitted.
    return ReportSubmittedSchema.model_construct(
        _fields_set={*detail.model_fields_set, "care_entries_created"},
        **{name: getattr(detail, name) for name in detail.model_fields_set},
        care_entries_created=created_by.count(claims.sub),
    )


@router.delete(
    "/small-group-reports/{report_id}",
    name="delete_small_group_report",
    description="Delete a report and its attendance",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(require_permission("smallGroupReports", "delete")),
        Depends(rate_limit("20/minute", scope="delete_small_group_report")),
    ],
)
def delete_small_group_report(
    report_id: int, db: MembersSessionDep, scope: SmallGroupScopeDep, claims: CurrentClaimsDep
) -> Response:
    report = _report_or_404(db, report_id, scope)

    def unlink_cares(session: Session, deleted: SmallGroupReport) -> None:
        unlink_report_sources(session, deleted.id, user_id=claims.sub)

    try:
        delete_report(db, report, before_delete=unlink_cares, member_id=scope.member_id)
    except SmallGroupClosedError as exc:
        raise _http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/no-meeting-weeks",
    name="mark_no_meeting_week",
    description="Mark a whole week as no meeting for every open group; a re-run marks the groups still empty",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "The week was already marked; its reason is kept"}},
    dependencies=[
        Depends(require_permission("smallGroups", "all")),
        Depends(require_permission("smallGroupReports", "create")),
        Depends(rate_limit("10/minute", scope="mark_no_meeting_week")),
    ],
)
def post_no_meeting_week(
    body: NoMeetingWeekBodySchema, db: MembersSessionDep, member: CurrentMemberDep, response: Response
) -> NoMeetingWeekMarkSchema:
    try:
        if member is None:
            raise MemberRequiredToSubmitError
        mark = mark_no_meeting_week(
            db, day=body.date, reason=body.reason, member_id=member.id, today=church_today()
        )
    except (MemberRequiredToSubmitError, FutureWeekError) as exc:
        raise _http_error(exc) from exc
    if not mark.created:
        response.status_code = status.HTTP_200_OK
    return NoMeetingWeekMarkSchema(
        **_no_meeting_week_schema(mark.week).model_dump(),
        marked=mark.marked,
        skipped=NoMeetingWeekSkippedSchema(
            reported=mark.skipped_reported, no_meeting_day=mark.skipped_no_meeting_day
        ),
    )


@router.patch(
    "/no-meeting-weeks/{week_id}",
    name="update_no_meeting_week",
    description="Change a church-wide no meeting's reason, on the week and every report still linked to it",
    dependencies=[
        Depends(require_permission("smallGroups", "all")),
        Depends(require_permission("smallGroupReports", "update")),
        Depends(rate_limit("20/minute", scope="update_no_meeting_week")),
    ],
)
def patch_no_meeting_week(
    week_id: int, body: NoMeetingWeekReasonBodySchema, db: MembersSessionDep
) -> NoMeetingWeekSchema:
    try:
        week = update_no_meeting_week_reason(db, week_id, body.reason)
    except NoMeetingWeekNotFoundError as exc:
        raise _http_error(exc) from exc
    return _no_meeting_week_schema(week)


@router.delete(
    "/no-meeting-weeks/{week_id}",
    name="delete_no_meeting_week",
    description="Undo a church-wide no meeting: delete the reports still linked to it, then the week",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(require_permission("smallGroups", "all")),
        Depends(require_permission("smallGroupReports", "delete")),
        Depends(rate_limit("10/minute", scope="delete_no_meeting_week")),
    ],
)
def undo_no_meeting_week(week_id: int, db: MembersSessionDep) -> Response:
    try:
        delete_no_meeting_week(db, week_id)
    except NoMeetingWeekNotFoundError as exc:
        raise _http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
