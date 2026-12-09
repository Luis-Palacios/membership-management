"""The person timeline as the API sends it: query parameters and the response."""

from dataclasses import dataclass
from datetime import date
from typing import Annotated

from fastapi import Depends, HTTPException, Query
from sqlalchemy.orm import Session

from membership_management.api.access import GuestScope, MemberScope, viewable_people
from membership_management.api.care_access import CareContext
from membership_management.api.care_log import entry_schemas
from membership_management.api.church_time import church_now, church_today
from membership_management.api.jwt_auth import AuthClaims
from membership_management.api.prayer_access import PrayerContext
from membership_management.api.prayer_requests import request_refs, row_schemas
from membership_management.api.report_items import segment_schemas, tagged_in
from membership_management.api.schemas.person import PersonSchema
from membership_management.api.schemas.person_timeline import (
    PersonTimelineSchema,
    TimelineAttendanceSchema,
    TimelineCareEntrySchema,
    TimelineCareLogEntrySchema,
    TimelineCareOwnerSchema,
    TimelineCareSchema,
    TimelineChangedBySchema,
    TimelineCountsSchema,
    TimelineEntrySchema,
    TimelineGroupSchema,
    TimelineItemSchema,
    TimelineObservationSchema,
    TimelinePrayerEntrySchema,
    TimelineReportEntrySchema,
    TimelineRowSchema,
    TimelineStatusEntrySchema,
    TimelineSubmitterSchema,
)
from membership_management.data.small_groups.results import (
    PersonKey,
    PersonTimeline,
    TimelineCareEntry,
    TimelineCareLogEntry,
    TimelineEntry,
    TimelineGroup,
    TimelinePrayerEntry,
    TimelineReportEntry,
    TimelineRow,
    TimelineStatusEntry,
)
from membership_management.data.small_groups.timeline_services import TimelineRangeError, resolve_range


@dataclass(frozen=True)
class TimelineParams:
    """Validated query: either `latest`, or a resolved date range and an optional group."""

    from_date: date | None
    to_date: date | None
    small_group_id: int | None
    latest: int | None


def get_timeline_params(
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    small_group_id: Annotated[int | None, Query(alias="smallGroupId")] = None,
    latest: Annotated[int | None, Query(ge=1, le=10)] = None,
) -> TimelineParams:
    if latest is not None:
        if from_date is not None or to_date is not None or small_group_id is not None:
            raise HTTPException(
                status_code=422, detail="latest can't be combined with from, to or smallGroupId."
            )
        return TimelineParams(None, None, None, latest)
    try:
        start, end = resolve_range(from_date, to_date, today=church_today())
    except TimelineRangeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return TimelineParams(start, end, small_group_id, None)


TimelineParamsDep = Annotated[TimelineParams, Depends(get_timeline_params)]


def _group(group: TimelineGroup) -> TimelineGroupSchema:
    return TimelineGroupSchema(id=group.id, name=group.name, audience=group.audience)


def _status_entry(entry: TimelineStatusEntry) -> TimelineStatusEntrySchema:
    change = entry.change
    changed_by = None
    if change.changed_by_member_id is not None and change.changed_by_name is not None:
        changed_by = TimelineChangedBySchema(
            member_id=change.changed_by_member_id, name=change.changed_by_name
        )
    return TimelineStatusEntrySchema(
        date=entry.entry_date,
        status=change.status,
        reason=change.reason,
        note=change.note,
        changed_by=changed_by,
    )


def timeline_schema(
    db: Session,
    claims: AuthClaims,
    person: PersonSchema,
    timeline: PersonTimeline,
    member_scope: MemberScope,
    guest_scope: GuestScope,
    care: CareContext,
    prayer: PrayerContext,
) -> PersonTimelineSchema:
    """Chips follow rule 12 for the caller; the person's own is viewable (the caller is on their page)."""
    own: PersonKey = (person.type, person.id)
    reports = [entry.row for entry in timeline.entries if isinstance(entry, TimelineReportEntry)]
    viewable = viewable_people(
        db,
        claims,
        tagged_in(item for row in reports for item in row.items),
        member_scope,
        guest_scope,
    ) | {own}
    # Prayer requests rules 21 and 27: the pill on a report's prayer and praise items, and the request rows.
    refs = request_refs(
        db,
        prayer.viewer,
        (item.prayer_request_id for row in reports for item in row.items),
    )
    prayer_entries = [entry for entry in timeline.entries if isinstance(entry, TimelinePrayerEntry)]
    prayer_schemas = iter(row_schemas(db, prayer, [entry.row for entry in prayer_entries]))

    def row_schema(row: TimelineRow) -> TimelineRowSchema:
        return TimelineRowSchema(
            report_id=row.report_id,
            meeting_date=row.meeting_date,
            small_group=_group(row.small_group),
            attendance=TimelineAttendanceSchema(
                role=row.attendance.role,
                attended_group=row.attendance.attended_group,
                attended_church=row.attendance.attended_church,
            )
            if row.attendance is not None
            else None,
            observation=TimelineObservationSchema(
                text=row.observation.text,
                submitted_by=TimelineSubmitterSchema(
                    member_id=row.observation.submitted_by_member_id,
                    name=row.observation.submitted_by_name,
                ),
            )
            if row.observation is not None
            else None,
            items=[
                TimelineItemSchema(
                    id=item.id,
                    section=item.section,
                    segments=segment_schemas(item.segments, viewable),
                    prayer_request=refs.get(item.prayer_request_id)
                    if item.prayer_request_id is not None
                    else None,
                )
                for item in row.items
            ],
        )

    care_entries = [entry for entry in timeline.entries if isinstance(entry, TimelineCareLogEntry)]
    care_schemas = iter(entry_schemas(db, care, [entry.entry for entry in care_entries], now=church_now()))

    def entry_schema(entry: TimelineEntry) -> TimelineEntrySchema:
        if isinstance(entry, TimelineReportEntry):
            return TimelineReportEntrySchema(date=entry.entry_date, report=row_schema(entry.row))
        if isinstance(entry, TimelineCareLogEntry):
            return TimelineCareLogEntrySchema(date=entry.entry_date, entry=next(care_schemas))
        if isinstance(entry, TimelinePrayerEntry):
            return TimelinePrayerEntrySchema(
                date=entry.entry_date, event=entry.event, prayer_request=next(prayer_schemas)
            )
        if isinstance(entry, TimelineCareEntry):
            return TimelineCareEntrySchema(
                date=entry.entry_date,
                event=entry.event,
                care=TimelineCareSchema(
                    id=entry.care.id,
                    title=entry.care.title,
                    status=entry.care.status,
                    visibility=entry.care.visibility,
                    owners=[TimelineCareOwnerSchema(member_id=i, name=n) for i, n in entry.care.owners],
                ),
            )
        return _status_entry(entry)

    return PersonTimelineSchema(
        person=person,
        from_date=timeline.from_date,
        to_date=timeline.to_date,
        earliest_date=timeline.earliest_date,
        groups=[_group(g) for g in timeline.groups],
        counts=TimelineCountsSchema(
            notes=timeline.counts.notes,
            prayer=timeline.counts.prayer,
            praise=timeline.counts.praise,
            follow_up=timeline.counts.follow_up,
            care_log=timeline.counts.care_log,
            care=timeline.counts.care,
        ),
        entries=[entry_schema(entry) for entry in timeline.entries],
    )
