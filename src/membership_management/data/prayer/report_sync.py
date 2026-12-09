"""Reports and prayer requests (prayer requests rules 5 to 10). `small_groups/services.py` calls this
when a report is submitted, edited or deleted, inside the report's own transaction; it imports models
only, never `prayer.services` (which imports the report services)."""

from collections.abc import Sequence

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from membership_management.data.members.models import Member
from membership_management.data.prayer.errors import PrayerInvalidError
from membership_management.data.prayer.events import add_update
from membership_management.data.prayer.models import (
    PrayerRequest,
    PrayerRequestUpdate,
    PrayerStatus,
    PrayerUpdateKind,
    PrayerVisibility,
)
from membership_management.data.prayer.people import set_people
from membership_management.data.small_groups.models import ReportSection, SmallGroupReport
from membership_management.data.small_groups.results import person_key


def check_item_links(
    session: Session,
    *,
    group_id: int,
    report_id: int | None,
    items: Sequence[tuple[ReportSection, int | None]],
) -> None:
    """The `prayerRequestId` of each item of a save (rules 9 and 10), before anything is written: a prayer
    item may only carry a request created from this report (one item per request), a praise item one of
    the report's group, a follow-up none. Anything else is 422 `prayer_request`."""
    ids = {request_id for _, request_id in items if request_id is not None}
    if not ids:
        return
    rows = {
        row.id: row
        for row in session.execute(
            select(PrayerRequest.id, PrayerRequest.small_group_id, PrayerRequest.source_report_id).where(
                PrayerRequest.id.in_(ids)
            )
        )
    }
    prayer_ids: set[int] = set()
    for section, request_id in items:
        if request_id is None:
            continue
        row = rows.get(request_id)
        if section == ReportSection.FOLLOW_UP:
            raise PrayerInvalidError(
                "prayer_request", "Invalid prayer_request: a follow-up item can't be linked to a request."
            )
        if section == ReportSection.PRAYER:
            if (
                row is None
                or report_id is None
                or row.source_report_id != report_id
                or request_id in prayer_ids
            ):
                raise PrayerInvalidError(
                    "prayer_request", "Invalid prayer_request: it isn't one of this report's prayer requests."
                )
            prayer_ids.add(request_id)
        elif row is None or row.small_group_id != group_id:
            raise PrayerInvalidError(
                "prayer_request",
                "Invalid prayer_request: it must be a prayer request of this report's small group.",
            )


def sync_report_requests(session: Session, report: SmallGroupReport, *, member_id: int) -> None:
    """Rules 5, 6 and 9, for a submitted held report whose items were just written (`report.items`):
    every prayer item has its request. An item with an id (already validated: this report's) gives the
    request its text and tags; one without is matched by exact text against this report's requests not
    matched yet (an older client can't make duplicates), else gets a new one; a request whose item is
    gone is deleted if nobody touched it, else unlinked and kept. `member_id` is who writes."""
    session.flush()
    owned = _locked_owned(session, report)
    by_id = {request.id: request for request in owned}
    prayer_items = [item for item in report.items if item.section == ReportSection.PRAYER]
    matched: set[int] = set()
    for item in prayer_items:
        if item.prayer_request_id is not None and item.prayer_request_id in by_id:
            matched.add(item.prayer_request_id)
            request = by_id[item.prayer_request_id]
            request.text = item.text
            _follow_meeting_date(request, report)
            set_people(request, [person_key(p.member_id, p.guest_id) for p in item.people])
    for item in prayer_items:
        if item.prayer_request_id is not None and item.prayer_request_id in matched:
            continue
        found = next((r for r in owned if r.id not in matched and r.text == item.text), None)
        if found is None:
            found = _new_request(session, report, item.text, member_id)
            set_people(found, [person_key(p.member_id, p.guest_id) for p in item.people])
            session.flush()
        else:
            _follow_meeting_date(found, report)
        matched.add(found.id)
        item.prayer_request_id = found.id
    for request in owned:
        if request.id not in matched:
            _release(session, report, request, member_id)
    session.flush()


def release_report_requests(session: Session, report: SmallGroupReport, *, member_id: int | None) -> None:
    """Rule 9, for a report about to be deleted: each of its requests is deleted if nobody touched it, else
    unlinked and kept."""
    for request in _locked_owned(session, report):
        _release(session, report, request, member_id)
    session.flush()


def _locked_owned(session: Session, report: SmallGroupReport) -> list[PrayerRequest]:
    """The report's requests, row-locked: a note, *Still praying* or status change on one (they lock it
    first) finishes before "untouched" is decided, so it can't be cascade-deleted from under them. The
    rows are re-read, not taken from the session's earlier copies."""
    return list(
        session.scalars(
            select(PrayerRequest)
            .where(PrayerRequest.source_report_id == report.id)
            .order_by(PrayerRequest.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def _follow_meeting_date(request: PrayerRequest, report: SmallGroupReport) -> None:
    """Rule 5: a request made in a report is asked on its meeting date, so moving the meeting moves it. Not
    past the answer: an answered request keeps its date when the new one would come after `answered_on`."""
    if request.answered_on is not None and request.answered_on < report.meeting_date:
        return
    request.requested_on = report.meeting_date


def _new_request(session: Session, report: SmallGroupReport, text: str, member_id: int) -> PrayerRequest:
    """Rule 5: the report's group, the meeting date, `group` visibility, and whoever submitted the report as
    author (`member_id`, who writes, only when nobody has: an edit by someone else doesn't take it over)."""
    author = session.get_one(Member, report.submitted_by_member_id or member_id)
    request = PrayerRequest(
        small_group_id=report.small_group_id,
        requested_on=report.meeting_date,
        text=text,
        visibility=PrayerVisibility.GROUP,
        author_user_id=author.user_id or "",
        author_member_id=author.id,
        source_report_id=report.id,
    )
    session.add(request)
    session.flush()
    add_update(
        session,
        request,
        PrayerUpdateKind.CREATED,
        member_id=member_id,
        data={"reportId": report.id, "meetingDate": report.meeting_date.isoformat()},
    )
    return request


def _untouched(session: Session, request: PrayerRequest) -> bool:
    """Rule 9: no update, no *Still praying*, still `praying`, visibility and Others unchanged."""
    if (
        request.status != PrayerStatus.PRAYING
        or request.visibility != PrayerVisibility.GROUP
        or request.others is not None
    ):
        return False
    return not session.scalar(
        select(
            exists().where(
                PrayerRequestUpdate.prayer_request_id == request.id,
                PrayerRequestUpdate.kind != PrayerUpdateKind.CREATED,
            )
        )
    )


def _release(
    session: Session, report: SmallGroupReport, request: PrayerRequest, member_id: int | None
) -> None:
    if _untouched(session, request):
        session.delete(request)
        return
    request.source_report_id = None
    request.unlinked_from_report = True
    add_update(
        session,
        request,
        PrayerUpdateKind.UNLINKED,
        member_id=member_id,
        data={"reportId": report.id, "meetingDate": report.meeting_date.isoformat()},
    )
