import calendar
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, joinedload

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.case_services import care_query
from membership_management.data.care.models import CareCase
from membership_management.data.care.queries import (
    person_timeline_care_ids_query,
    person_timeline_care_log_query,
    person_timeline_earliest_care_log_query,
)
from membership_management.data.care.services import load_entries
from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.prayer.lists import build_rows
from membership_management.data.prayer.models import PrayerRequest, PrayerRequestPerson, PrayerStatus
from membership_management.data.prayer.queries import (
    prayer_changeable_condition,
    prayer_deletable_condition,
    prayer_visible_condition,
)
from membership_management.data.query_helpers import all_as
from membership_management.data.small_groups.models import ReportSection, SmallGroupRole
from membership_management.data.small_groups.queries import people_query
from membership_management.data.small_groups.report_items import Segment, tagged_people, text_to_segments
from membership_management.data.small_groups.results import (
    PersonKey,
    PersonTimeline,
    ReportItemRow,
    ReportItemView,
    TaggedPersonRow,
    TimelineAttendance,
    TimelineCare,
    TimelineCareEntry,
    TimelineCareLogEntry,
    TimelineCounts,
    TimelineEntry,
    TimelineGroup,
    TimelineGroupRow,
    TimelineObservation,
    TimelinePeriod,
    TimelinePrayerEntry,
    TimelineReportEntry,
    TimelineReportRow,
    TimelineRow,
    TimelineStatusEntry,
    TimelineStatusRow,
)
from membership_management.data.small_groups.timeline_queries import (
    person_timeline_earliest_status_change_query,
    person_timeline_groups_query,
    person_timeline_items_query,
    person_timeline_periods_query,
    person_timeline_reports_query,
    person_timeline_status_changes_query,
)

# Report tags, person timeline: the default window and the longest one.
DEFAULT_RANGE_MONTHS = 3
MAX_RANGE_DAYS = 731


class TimelineRangeError(Exception):
    """The requested dates are not a valid range; the message is the 422 `detail`."""


def _months_back(d: date, months: int) -> date:
    """`d` minus whole months, clamped to the end of a shorter month (31 May - 3 = 28/29 Feb)."""
    index = d.year * 12 + (d.month - 1) - months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(d.day, calendar.monthrange(year, month + 1)[1]))


def resolve_range(from_: date | None, to: date | None, *, today: date) -> tuple[date, date]:
    """`to` defaults to today, `from` to three months before `to` plus a day; validates both."""
    end = to if to is not None else today
    if end > today:
        raise TimelineRangeError("The range can't end in the future.")
    start = from_ if from_ is not None else _months_back(end, DEFAULT_RANGE_MONTHS) + timedelta(days=1)
    if start > end:
        raise TimelineRangeError("The range must start on or before its end.")
    if (end - start).days > MAX_RANGE_DAYS:
        raise TimelineRangeError("The range can't be longer than 2 years.")
    return start, end


def _role_on(periods: Iterable[TimelinePeriod], small_group_id: int, d: date) -> SmallGroupRole | None:
    """The role of the period covering `d`; on a role change day, the one still running after it."""
    covering = [
        p
        for p in periods
        if p.small_group_id == small_group_id and p.joined_at <= d and (p.left_at is None or p.left_at >= d)
    ]
    if not covering:
        return None
    best = max(covering, key=lambda p: (p.left_at is None or p.left_at > d, p.joined_at, p.period_id))
    return best.role


def _visible_parts(
    report: TimelineReportRow,
    items: list[ReportItemRow],
    periods: list[TimelinePeriod],
    *,
    in_audience: bool,
) -> tuple[list[ReportItemRow], TimelineAttendance | None, TimelineObservation | None]:
    """Rule 23 for one report: attendance, observation and follow-up items need the observation audience."""
    shown = [i for i in items if in_audience or i.section != ReportSection.FOLLOW_UP]
    attendance = None
    observation = None
    if in_audience and report.attended_group is not None and report.attended_church is not None:
        attendance = TimelineAttendance(
            _role_on(periods, report.small_group_id, report.meeting_date),
            report.attended_group,
            report.attended_church,
        )
        text = (report.observation or "").strip()
        if text:
            observation = TimelineObservation(text, report.submitted_by_member_id, report.submitted_by_name)
    return shown, attendance, observation


@dataclass(frozen=True)
class _TimelineRequest:
    """What every source is given: the person, the caller's access, and `latest` or the range."""

    person: PersonKey
    # The caller's observation audience: every group (None) or just these.
    observation_groups: frozenset[int] | None
    from_: date | None
    to: date | None
    small_group_id: int | None
    latest: int | None
    # Who sees care log entries (care spec rule 8) and today, for the plans still ahead.
    care_viewer: CareLogViewer
    today: date
    # The church date of a moment (the API's `church_date`), for the cares' dates.
    care_date: Callable[[datetime], date]
    # Who sees prayer requests (prayer requests rule 19) and the instant before which one needs an update.
    prayer_viewer: PrayerViewer
    prayer_cutoff: datetime


class _SourceResult(NamedTuple):
    # Already filtered for the caller and by the request, newest first, at most `latest`.
    entries: list[TimelineEntry]
    # The source's oldest entry and its groups, for this caller but whatever the range and group.
    earliest_date: date | None
    groups: list[TimelineGroup]


def _report_source(session: Session, request: _TimelineRequest) -> _SourceResult:
    """The held reports the person has an attendance line in or is tagged in (report tags rules 21 to 23)."""
    person, observation_groups = request.person, request.observation_groups
    group_rows = all_as(session, person_timeline_groups_query(person, observation_groups), TimelineGroupRow)
    reports = all_as(
        session,
        person_timeline_reports_query(
            person,
            observation_groups,
            from_=request.from_,
            to=request.to,
            small_group_id=request.small_group_id,
            latest=request.latest,
        ),
        TimelineReportRow,
    )
    periods = list(all_as(session, person_timeline_periods_query(person), TimelinePeriod))
    items_by_report: dict[int, list[ReportItemRow]] = defaultdict(list)
    report_ids = [report.report_id for report in reports]
    if report_ids:
        for item in all_as(session, person_timeline_items_query(person, report_ids), ReportItemRow):
            items_by_report[item.report_id].append(item)

    visible = [
        (
            report,
            *_visible_parts(
                report,
                items_by_report[report.report_id],
                periods,
                in_audience=observation_groups is None or report.small_group_id in observation_groups,
            ),
        )
        for report in reports
    ]
    names = _names(session, [item for _, items, _, _ in visible for item in items])
    entries: list[TimelineEntry] = [
        TimelineReportEntry(
            report.meeting_date,
            TimelineRow(
                report.report_id,
                report.meeting_date,
                TimelineGroup(report.small_group_id, report.small_group_name, report.small_group_audience),
                attendance,
                observation,
                [_item_view(i, names) for i in items],
            ),
        )
        for report, items, attendance, observation in visible
    ]
    return _SourceResult(
        entries,
        min((g.earliest_date for g in group_rows), default=None),
        [TimelineGroup(g.id, g.name, g.audience) for g in group_rows],
    )


def _status_source(session: Session, request: _TimelineRequest) -> _SourceResult:
    """The person's status changes, on their effective date. Whoever can open the timeline sees them,
    reason and note included (inactive-guests rule 13). They have no group, so picking one hides them."""
    entries: list[TimelineEntry] = []
    if request.small_group_id is None:
        changes = all_as(
            session,
            person_timeline_status_changes_query(
                request.person, from_=request.from_, to=request.to, latest=request.latest
            ),
            TimelineStatusRow,
        )
        entries = [TimelineStatusEntry(change.effective_date, change) for change in changes]
    earliest = session.scalar(person_timeline_earliest_status_change_query(request.person))
    return _SourceResult(entries, earliest, [])


def _care_log_source(session: Session, request: _TimelineRequest) -> _SourceResult:
    """The care log entries about the person that the caller sees (care spec rule 13): planned ones with
    their badge, cancelled ones left out. The range applies to their date, except plans still ahead, which
    are always listed (they are *Coming up*). They have no group, so picking one hides them."""
    entries: list[TimelineEntry] = []
    if request.small_group_id is None:
        found = session.execute(
            person_timeline_care_log_query(
                request.care_viewer,
                request.person,
                today=request.today,
                from_=request.from_,
                to=request.to,
                latest=request.latest,
            )
        ).all()
        loaded = {e.id: e for e in load_entries(session, [row.id for row in found])}
        entries = [TimelineCareLogEntry(row.entry_date, loaded[row.id]) for row in found if row.id in loaded]
    earliest = session.scalar(person_timeline_earliest_care_log_query(request.care_viewer, request.person))
    return _SourceResult(entries, earliest, [])


def _care_source(session: Session, request: _TimelineRequest) -> _SourceResult:
    """The cares about the person that the caller can open (care spec rule 38): *Care started* on the church
    date of `created_at`, *Care closed* on that of `closed_at`. They have no group, so picking one hides
    them; a cancelled state doesn't apply. The range applies to their date."""
    ids = list(session.scalars(person_timeline_care_ids_query(request.care_viewer, request.person)))
    cares = list(session.scalars(care_query().where(CareCase.id.in_(ids)))) if ids else []
    found: list[TimelineCareEntry] = []
    for care in cares:
        info = TimelineCare(
            care.id,
            care.title,
            care.status,
            care.visibility,
            [(o.member_id, o.member.name) for o in care.owners],
        )
        found.append(TimelineCareEntry(request.care_date(care.created_at), "started", info))
        if care.closed_at is not None:
            found.append(TimelineCareEntry(request.care_date(care.closed_at), "closed", info))
    earliest = min((e.entry_date for e in found), default=None)
    entries: list[TimelineEntry] = []
    if request.small_group_id is None:
        in_range = [
            e
            for e in found
            if request.from_ is None or request.to is None or request.from_ <= e.entry_date <= request.to
        ]
        # Newest first; on a day a close goes above the start.
        in_range.sort(key=lambda e: (e.entry_date, e.event == "closed", e.care.id), reverse=True)
        entries = list(in_range[: request.latest] if request.latest is not None else in_range)
    return _SourceResult(entries, earliest, [])


def _prayer_source(session: Session, request: _TimelineRequest) -> _SourceResult:
    """The prayer requests that tag the person and the caller can open (prayer requests rule 27): one
    *Prayer request* on `requested_on` for a request with no report (a report's already shows as its item
    in the report row), and one *Prayer answered* on `answered_on` for an answered one. Picking a group
    keeps that group's requests only. The range applies to each row's date."""
    person_kind, person_id = request.person
    tagged = exists().where(
        PrayerRequestPerson.prayer_request_id == PrayerRequest.id,
        (PrayerRequestPerson.member_id if person_kind == "member" else PrayerRequestPerson.guest_id)
        == person_id,
    )
    viewer = request.prayer_viewer
    query = (
        select(
            PrayerRequest,
            prayer_changeable_condition(viewer).label("can_change"),
            prayer_deletable_condition(viewer).label("can_delete"),
        )
        # What the row's schema reads, so a long list costs no query per request.
        .options(
            joinedload(PrayerRequest.small_group),
            joinedload(PrayerRequest.author),
            joinedload(PrayerRequest.source_report),
        )
        .where(prayer_visible_condition(viewer), tagged)
    )
    if request.small_group_id is not None:
        query = query.where(PrayerRequest.small_group_id == request.small_group_id)
    found = [(r[0], bool(r[1]), bool(r[2])) for r in session.execute(query)]
    rows = {row.request.id: row for row in build_rows(session, found, request.prayer_cutoff)}
    all_entries: list[TimelineEntry] = []
    for prayer, _, _ in found:
        row = rows[prayer.id]
        if prayer.source_report_id is None:
            all_entries.append(TimelinePrayerEntry(prayer.requested_on, "requested", row))
        if prayer.status == PrayerStatus.ANSWERED and prayer.answered_on is not None:
            all_entries.append(TimelinePrayerEntry(prayer.answered_on, "answered", row))
    earliest = min((e.entry_date for e in all_entries if isinstance(e, TimelinePrayerEntry)), default=None)
    entries = [
        e
        for e in all_entries
        if isinstance(e, TimelinePrayerEntry)
        and (request.from_ is None or request.to is None or request.from_ <= e.entry_date <= request.to)
    ]
    # Newest first; on a day the answer goes above the request.
    entries.sort(key=lambda e: (e.entry_date, e.event == "answered", e.row.request.id), reverse=True)
    if request.latest is not None:
        entries = entries[: request.latest]
    return _SourceResult(list[TimelineEntry](entries), earliest, [])


# A new kind of entry is one more source here and in `TimelineEntry`. No source knows about the others.
# The order breaks ties on a date: an earlier source's entries go above a later one's (rule 15): status
# changes, then care log entries, then cares, then prayer requests, then reports.
_SOURCES = (_status_source, _care_log_source, _care_source, _prayer_source, _report_source)


def get_person_timeline(
    session: Session,
    person: PersonKey,
    *,
    observation_groups: frozenset[int] | None,
    from_: date | None,
    to: date | None,
    small_group_id: int | None,
    latest: int | None,
    care_viewer: CareLogViewer,
    today: date,
    care_date: Callable[[datetime], date],
    prayer_viewer: PrayerViewer,
    prayer_cutoff: datetime,
) -> PersonTimeline:
    """A member's or guest's timeline as the caller may see it, merged from every source.

    `observation_groups` is the caller's observation audience: every group (None) or just these.
    `care_viewer` is the caller for care log entries and `today` the church date. With `latest`, the
    newest N visible entries of any date, kind and group; otherwise `from_` and `to` (already resolved)
    and optionally one group.
    """
    if latest is None and (from_ is None or to is None):
        raise ValueError("a timeline needs `latest` or both dates; use resolve_range")
    request = _TimelineRequest(
        person,
        observation_groups,
        from_,
        to,
        small_group_id,
        latest,
        care_viewer,
        today,
        care_date,
        prayer_viewer,
        prayer_cutoff,
    )
    results = [source(session, request) for source in _SOURCES]

    all_entries = [entry for result in results for entry in result.entries]
    # A stable sort, so within a date the entries stay in source order, each source's newest first.
    entries = sorted(all_entries, key=lambda entry: entry.entry_date, reverse=True)
    if latest is not None:
        entries = entries[:latest]
    rows = [entry.row for entry in entries if isinstance(entry, TimelineReportEntry)]
    shown_items = [item for row in rows for item in row.items]
    counts = TimelineCounts(
        notes=sum(1 for row in rows if row.observation is not None),
        # The Prayer chip covers the report rows' prayer items and the prayer request rows (rule 27).
        prayer=sum(1 for i in shown_items if i.section == ReportSection.PRAYER)
        + sum(1 for entry in entries if isinstance(entry, TimelinePrayerEntry)),
        praise=sum(1 for i in shown_items if i.section == ReportSection.PRAISE),
        follow_up=sum(1 for i in shown_items if i.section == ReportSection.FOLLOW_UP),
        care_log=sum(1 for entry in entries if isinstance(entry, TimelineCareLogEntry)),
        care=sum(1 for entry in entries if isinstance(entry, TimelineCareEntry)),
    )
    return PersonTimeline(
        from_,
        to,
        min((r.earliest_date for r in results if r.earliest_date is not None), default=None),
        sorted((g for r in results for g in r.groups), key=lambda g: (g.name, g.id)),
        counts,
        entries,
    )


def _names(session: Session, items: Iterable[ReportItemRow]) -> dict[PersonKey, str]:
    """Current names of everyone the items tag (the person included): one query for the response."""
    tagged = {person for item in items for person in tagged_people(item.text)}
    member_ids = frozenset(i for kind, i in tagged if kind == "member")
    guest_ids = frozenset(i for kind, i in tagged if kind == "guest")
    if not tagged:
        return {}
    rows = all_as(session, people_query(member_ids, guest_ids), TaggedPersonRow)
    return {(row.kind, row.id): row.name for row in rows}


def _item_view(item: ReportItemRow, names: dict[PersonKey, str]) -> ReportItemView:
    segments: list[Segment] = text_to_segments(item.text, names)
    return ReportItemView(item.id, ReportSection(item.section), segments, item.prayer_request_id)
