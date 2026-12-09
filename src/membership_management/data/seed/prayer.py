from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from membership_management.data.members.models import Member, MemberStatus
from membership_management.data.prayer.models import (
    PrayerAnswerKind,
    PrayerRequest,
    PrayerRequestPerson,
    PrayerRequestUpdate,
    PrayerStatus,
    PrayerUpdateKind,
    PrayerVisibility,
)
from membership_management.data.seed.care import _elders
from membership_management.data.seed.context import MANAGUA_TZ, SeedContext
from membership_management.data.small_groups.models import (
    ReportSection,
    ReportStatus,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportItem,
    SmallGroupRole,
)

# How many of the recent reports' prayer items become requests (the migration's backfill does the same
# for the last 8 church weeks), and how far back they are taken.
LINKED_REQUESTS = 14
WEEKS_BACK = 8


def seed_prayer(ctx: SeedContext) -> None:
    """Prayer requests (prayer requests spec): a request for each recent report's prayer item, then
    one of each state among them (answered, closed, with notes, needing an update) and three with no
    report (a group's, the church's for all leaders, an elder's private one).

    Draws no random numbers, so it can run last without moving anything. Authors are the report's
    submitters (`seed-user-<member id>` unless they have an account) and the made-up elders of the
    conversations seeder. Dates are relative to today.
    """
    session = ctx.session
    today = ctx.today
    elders = _elders(ctx)
    items = session.execute(
        select(SmallGroupReportItem, SmallGroupReport)
        .join(SmallGroupReport, SmallGroupReport.id == SmallGroupReportItem.report_id)
        .where(
            SmallGroupReportItem.section == ReportSection.PRAYER,
            SmallGroupReport.status == ReportStatus.SUBMITTED,
            SmallGroupReport.held.is_(True),
            SmallGroupReport.meeting_date >= today - timedelta(weeks=WEEKS_BACK),
            SmallGroupReport.meeting_date <= today,
        )
        .order_by(SmallGroupReport.meeting_date.desc(), SmallGroupReport.id, SmallGroupReportItem.position)
        .limit(LINKED_REQUESTS)
    ).all()

    from_reports: list[PrayerRequest] = []
    for item, report in items:
        author = session.get_one(Member, report.submitted_by_member_id or report.started_by_member_id)
        submitted = report.submitted_at or _at(report.meeting_date, 20)
        request = PrayerRequest(
            small_group_id=report.small_group_id,
            requested_on=report.meeting_date,
            text=item.text,
            visibility=PrayerVisibility.GROUP,
            author_user_id=author.user_id or f"seed-user-{author.id}",
            author_member_id=author.id,
            source_report_id=report.id,
            last_activity_at=submitted,
            created_at=submitted,
            people=[PrayerRequestPerson(member_id=p.member_id, guest_id=p.guest_id) for p in item.people],
        )
        session.add(request)
        session.flush()
        _event(
            session,
            request,
            PrayerUpdateKind.CREATED,
            author.id,
            submitted,
            data={"reportId": report.id, "meetingDate": report.meeting_date.isoformat()},
        )
        item.prayer_request_id = request.id
        from_reports.append(request)

    if len(from_reports) >= 4:
        _answer(session, from_reports[0], today)
        _note(session, from_reports[1], "Surgery moved to next week.", today - timedelta(days=2))
        _close(session, from_reports[2], today)
        # The oldest one has had no news for 10 weeks: it shows under *Needs an update*.
        _stale(from_reports[-1], today)

    _without_report(ctx, elders)
    session.flush()


def _at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), MANAGUA_TZ)


def _event(
    session: Session,
    request: PrayerRequest,
    kind: PrayerUpdateKind,
    member_id: int | None,
    created_at: datetime,
    *,
    text: str | None = None,
    data: dict[str, object] | None = None,
) -> None:
    session.add(
        PrayerRequestUpdate(
            prayer_request_id=request.id,
            kind=kind,
            text=text,
            data=data or {},
            author_member_id=member_id,
            created_at=created_at,
        )
    )


def _answer(session: Session, request: PrayerRequest, today: date) -> None:
    answered_on = max(request.requested_on, today - timedelta(days=3))
    when = _at(answered_on, 19)
    request.status = PrayerStatus.ANSWERED
    request.answer_kind = PrayerAnswerKind.AS_ASKED
    request.answer = "The results came back clear. Thank God."
    request.answered_on = answered_on
    request.last_activity_at = when
    _event(
        session,
        request,
        PrayerUpdateKind.STATUS_CHANGED,
        request.author_member_id,
        when,
        data={"status": "answered", "answerKind": "asAsked", "answeredOn": answered_on.isoformat()},
    )


def _note(session: Session, request: PrayerRequest, text: str, day: date) -> None:
    when = _at(max(request.requested_on, day), 18)
    _event(session, request, PrayerUpdateKind.NOTE, request.author_member_id, when, text=text)
    request.last_activity_at = when


def _close(session: Session, request: PrayerRequest, today: date) -> None:
    when = _at(max(request.requested_on, today - timedelta(days=1)), 17)
    request.status = PrayerStatus.CLOSED
    request.closed_note = "The family moved away."
    request.last_activity_at = when
    _event(
        session,
        request,
        PrayerUpdateKind.STATUS_CHANGED,
        request.author_member_id,
        when,
        text=request.closed_note,
        data={"status": "closed"},
    )


def _stale(request: PrayerRequest, today: date) -> None:
    if request.status == PrayerStatus.PRAYING:
        request.last_activity_at = min(request.last_activity_at, _at(today - timedelta(days=70), 12))


def _without_report(ctx: SeedContext, elders: list[tuple[int, str]]) -> None:
    """A group's own request, the church's for all leaders, and an elder's private one."""
    session = ctx.session
    today = ctx.today
    elder_member_id, elder_user_id = elders[0]
    group = session.scalars(
        select(SmallGroup).where(SmallGroup.closed_at.is_(None)).order_by(SmallGroup.id)
    ).first()
    tagged = session.scalars(
        select(Member.id).where(Member.status == MemberStatus.ACTIVE).order_by(Member.id)
    ).first()
    if group is not None:
        leader_id = session.scalars(
            select(SmallGroupMember.member_id).where(
                SmallGroupMember.small_group_id == group.id,
                SmallGroupMember.left_at.is_(None),
                SmallGroupMember.role == SmallGroupRole.LEADER,
            )
        ).first()
        author = session.get_one(Member, leader_id or elder_member_id)
        session.add(
            PrayerRequest(
                small_group_id=group.id,
                requested_on=today - timedelta(days=9),
                text="For the group's new meeting place.",
                visibility=PrayerVisibility.GROUP,
                author_user_id=author.user_id or f"seed-user-{author.id}",
                author_member_id=author.id,
                last_activity_at=_at(today - timedelta(days=9), 20),
                created_at=_at(today - timedelta(days=9), 20),
            )
        )
    session.add(
        PrayerRequest(
            requested_on=today - timedelta(days=5),
            text="For the church's week of prayer.",
            visibility=PrayerVisibility.ALL_LEADERS,
            author_user_id=elder_user_id,
            author_member_id=elder_member_id,
            last_activity_at=_at(today - timedelta(days=5), 9),
            created_at=_at(today - timedelta(days=5), 9),
            people=[PrayerRequestPerson(member_id=tagged)] if tagged is not None else [],
        )
    )
    session.add(
        PrayerRequest(
            requested_on=today - timedelta(days=4),
            text="A private matter an elder carries.",
            visibility=PrayerVisibility.PRIVATE,
            author_user_id=elder_user_id,
            author_member_id=elder_member_id,
            last_activity_at=_at(today - timedelta(days=4), 9),
            created_at=_at(today - timedelta(days=4), 9),
        )
    )
    session.flush()
    for request in session.scalars(
        select(PrayerRequest).where(PrayerRequest.source_report_id.is_(None)).order_by(PrayerRequest.id)
    ):
        _event(
            session,
            request,
            PrayerUpdateKind.CREATED,
            request.author_member_id,
            request.created_at,
            data={},
        )
