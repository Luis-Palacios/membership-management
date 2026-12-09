"""Prayer requests as the API sends them: the row, the detail with its stream, and the refs report items
and the timeline carry. Shared by every route that returns one."""

from collections.abc import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from membership_management.api.access import viewable_people
from membership_management.api.jwt_auth import has_permission
from membership_management.api.prayer_access import PrayerContext
from membership_management.api.report_items import segment_schemas
from membership_management.api.schemas.prayer_ref import PrayerRequestRefSchema
from membership_management.api.schemas.prayer_requests import (
    PrayerAuthorSchema,
    PrayerGroupSchema,
    PrayerLastUpdateSchema,
    PrayerRequestDetailSchema,
    PrayerRequestRowSchema,
    PrayerSourceSchema,
    PrayerStreamItemSchema,
)
from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.prayer.lists import PrayerRow, person_keys, stream_of
from membership_management.data.prayer.models import PrayerRequest, PrayerRequestUpdate, PrayerUpdateKind
from membership_management.data.prayer.queries import prayer_visible_condition
from membership_management.data.small_groups.models import ReportStatus


def can_open_report(ctx: PrayerContext, request: PrayerRequest) -> bool:
    """Whether the caller may open the request's source report: a submitted report of a group in their
    scope, with `smallGroupReports: view` (the report routes' own rule)."""
    report = request.source_report
    return (
        report is not None
        and report.status == ReportStatus.SUBMITTED
        and has_permission(ctx.claims, "smallGroupReports", "view")
        and ctx.group_scope is not None
        and ctx.group_scope.includes(report.small_group_id)
    )


def can_edit_report(ctx: PrayerContext, request: PrayerRequest) -> bool:
    """Rule 8: *Edit in the report* for people who can edit that report."""
    return (
        can_open_report(ctx, request)
        and has_permission(ctx.claims, "smallGroupReports", "update")
        and request.small_group is not None
        and request.small_group.closed_at is None
    )


def _author(request: PrayerRequest) -> PrayerAuthorSchema:
    return PrayerAuthorSchema(member_id=request.author_member_id, name=request.author.name)


def _update_author(update: PrayerRequestUpdate) -> PrayerAuthorSchema | None:
    if update.author_member_id is None or update.author is None:
        return None
    return PrayerAuthorSchema(member_id=update.author_member_id, name=update.author.name)


def row_schemas(db: Session, ctx: PrayerContext, rows: Sequence[PrayerRow]) -> list[PrayerRequestRowSchema]:
    """The rows as the caller sees them. Whether each tagged person is viewable is decided once for
    everyone on the page."""
    tagged = {person for row in rows for person in person_keys(row.request)}
    viewable = viewable_people(db, ctx.claims, tagged, ctx.member_scope, ctx.guest_scope)
    result: list[PrayerRequestRowSchema] = []
    for row in rows:
        request = row.request
        note = row.last_note
        result.append(
            PrayerRequestRowSchema(
                id=request.id,
                small_group=PrayerGroupSchema(id=request.small_group.id, name=request.small_group.name)
                if request.small_group is not None
                else None,
                requested_on=request.requested_on,
                segments=segment_schemas(row.segments, viewable),
                others=request.others,
                visibility=request.visibility,
                status=request.status,
                answer_kind=request.answer_kind,
                answer=request.answer,
                answered_on=request.answered_on,
                closed_note=request.closed_note,
                last_activity_at=request.last_activity_at,
                needs_update=row.needs_update,
                last_update=PrayerLastUpdateSchema(
                    text=note.text or "", created_at=note.created_at, author=_update_author(note)
                )
                if note is not None
                else None,
                source=PrayerSourceSchema(
                    report_id=request.source_report.id, meeting_date=request.source_report.meeting_date
                )
                if request.source_report is not None and can_open_report(ctx, request)
                else None,
                unlinked_from_report=request.unlinked_from_report,
                author=_author(request),
                can_change=row.can_change,
                can_delete=row.can_delete,
            )
        )
    return result


def stream_schemas(
    ctx: PrayerContext, updates: Iterable[PrayerRequestUpdate]
) -> list[PrayerStreamItemSchema]:
    """Rule 14. Only the author edits or deletes their own note, and only while they may update requests."""
    return [
        PrayerStreamItemSchema(
            id=update.id,
            kind=update.kind,
            text=update.text,
            data=update.data,
            author=_update_author(update),
            created_at=update.created_at,
            edited_at=update.edited_at,
            can_edit=update.kind == PrayerUpdateKind.NOTE
            and ctx.viewer.can_update
            and ctx.viewer.member_id is not None
            and update.author_member_id == ctx.viewer.member_id,
        )
        for update in updates
    ]


def detail_schema(db: Session, ctx: PrayerContext, row: PrayerRow) -> PrayerRequestDetailSchema:
    head = row_schemas(db, ctx, [row])[0]
    return PrayerRequestDetailSchema(
        **head.model_dump(),
        stream=stream_schemas(ctx, stream_of(db, row.request.id)),
        edit_in_report=can_edit_report(ctx, row.request),
    )


def request_refs(
    db: Session, viewer: PrayerViewer, request_ids: Iterable[int | None]
) -> dict[int, PrayerRequestRefSchema]:
    """Rule 21: status and answer kind of those requests the viewer can see (the others are left out:
    no pill). One query for a whole response."""
    ids = {i for i in request_ids if i is not None}
    if not ids or not viewer.can_view:
        return {}
    rows = db.execute(
        select(PrayerRequest.id, PrayerRequest.status, PrayerRequest.answer_kind).where(
            PrayerRequest.id.in_(ids), prayer_visible_condition(viewer)
        )
    ).all()
    return {
        row.id: PrayerRequestRefSchema(id=row.id, status=row.status, answer_kind=row.answer_kind)
        for row in rows
    }
