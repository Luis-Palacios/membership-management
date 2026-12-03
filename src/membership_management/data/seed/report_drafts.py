from datetime import datetime, time, timedelta

from sqlalchemy import exists, select

from membership_management.data.care.models import ReportCareDraft
from membership_management.data.members.models import Member
from membership_management.data.seed.context import MANAGUA_TZ, SeedContext
from membership_management.data.small_groups.models import (
    GroupAudience,
    ReportConversation,
    ReportStatus,
    SmallGroup,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupRole,
)
from membership_management.data.small_groups.results import RosterPerson
from membership_management.data.small_groups.services import NOT_FILED_WINDOW_DAYS, roster_on_date

# Bello Horizonte: attendance taken live, so everyone has the group answer and only some the church one.
LIVE_DRAFT_GROUP = "GP - #4"
LIVE_CHURCH_ANSWERS = 5
# Another group's forgotten report: a few people answered, then nothing.
FORGOTTEN_ANSWERS = 3


def seed_report_drafts(ctx: SeedContext) -> None:
    """Two drafts: `LIVE_DRAFT_GROUP`'s and the first other member group's. Every meeting in the window
    has a report by now, so each takes the date of its group's newest report without conversations, which
    it replaces: the date is then not filed for everyone else, and every seeded thread stays. No random
    numbers, so the other seeders' output doesn't move."""
    groups = ctx.session.scalars(
        select(SmallGroup).where(SmallGroup.audience == GroupAudience.MEMBERS).order_by(SmallGroup.id)
    ).all()
    live = next(g for g in groups if g.name == LIVE_DRAFT_GROUP)
    forgotten = next(g for g in groups if g.name != LIVE_DRAFT_GROUP)
    live_report = _replace_with_draft(
        ctx, live, group_answers=None, church_answers=LIVE_CHURCH_ANSWERS, saves=4
    )
    _queue_care(ctx, live_report)
    _replace_with_draft(
        ctx, forgotten, group_answers=FORGOTTEN_ANSWERS, church_answers=FORGOTTEN_ANSWERS, saves=1
    )
    ctx.session.flush()


def _replace_with_draft(
    ctx: SeedContext, group: SmallGroup, *, group_answers: int | None, church_answers: int, saves: int
) -> SmallGroupReport:
    """`group_answers` None means everyone. `saves` is the draft's version: more than one has been edited."""
    session = ctx.session
    report = session.scalars(
        select(SmallGroupReport)
        .where(
            SmallGroupReport.small_group_id == group.id,
            SmallGroupReport.held,
            SmallGroupReport.meeting_date >= ctx.today - timedelta(days=NOT_FILED_WINDOW_DAYS),
            ~exists().where(ReportConversation.report_id == SmallGroupReport.id),
        )
        .order_by(SmallGroupReport.meeting_date.desc())
        .limit(1)
    ).one()
    meeting_date = report.meeting_date
    session.delete(report)
    session.flush()  # Before the draft takes its date.
    roster = roster_on_date(session, group.id, meeting_date)
    leader_id = next(p.member_id for p in roster if p.role == SmallGroupRole.LEADER)
    started_at = datetime.combine(meeting_date, time(19, 30), MANAGUA_TZ)
    draft = SmallGroupReport(
        small_group=group,
        meeting_date=meeting_date,
        address=group.meeting_address,
        status=ReportStatus.DRAFT,
        version=saves,
        started_by_member_id=leader_id,
        started_at=started_at,
        last_edited_by_member_id=leader_id if saves > 1 else None,
        last_edited_at=started_at + timedelta(minutes=20) if saves > 1 else None,
        attendances=[
            SmallGroupReportAttendance(
                member_id=person.member_id,
                guest_id=person.guest_id,
                attended_group=True if group_answers is None or index < group_answers else None,
                attended_church=True if index < church_answers else None,
            )
            for index, person in enumerate(roster)
        ],
    )
    session.add(draft)
    session.flush()
    return draft


def _queue_care(ctx: SeedContext, report: SmallGroupReport) -> None:
    """Two entries queued by the draft's leader (Part 1d): a planned call on the row of the member who
    missed the most meetings in a row, and a planned message on the row of the newest member. The queue
    only holds what `POST .../care-drafts` stores, so submitting the seeded draft (as the leader, whose member
    is linked here to the made-up user `seed-user-<member id>`) creates real entries."""
    session = ctx.session
    roster = roster_on_date(session, report.small_group_id, report.meeting_date)
    members = [p for p in roster if p.member_id is not None and p.role == SmallGroupRole.MEMBER]
    if len(members) < 2:
        return
    missed = max(members, key=lambda p: (p.missed_streak, -(p.member_id or 0)))
    newer = max((p for p in members if p is not missed), key=lambda p: (p.joined_at, p.member_id or 0))
    leader_id = report.started_by_member_id
    leader_user = f"seed-user-{leader_id}"
    # The leader's member gets the made-up user the care seed uses for them, so the queue is submittable
    # (the writer's member must be linked to `author_user_id`). Its perms are auth-server's smallGroupLeader.
    leader = session.get(Member, leader_id)
    if leader is not None and leader.user_id is None:
        leader.user_id = leader_user
        session.flush()
    perms = {
        "members": ["view", "search", "update"],
        "guests": ["view", "search", "create", "update", "reactivate"],
        "ownProfile": ["update"],
        "smallGroups": ["view", "update", "manageMembers"],
        "smallGroupReports": ["view", "create", "update", "delete"],
        "careLog": ["view", "create"],
    }

    def queued(person: RosterPerson, payload: dict[str, object]) -> ReportCareDraft:
        return ReportCareDraft(
            report_id=report.id,
            author_user_id=leader_user,
            author_member_id=leader_id,
            member_id=person.member_id,
            payload={
                "status": "planned",
                "meetingMode": None,
                "occurredAtTime": None,
                "others": None,
                "participants": [],
                "heardFrom": None,
                "visibility": "leaders",
                **payload,
                "people": [{"memberId": person.member_id, "guestId": None}],
            },
            author_perms=perms,
        )

    session.add_all(
        [
            queued(
                missed,
                {
                    "kind": "call",
                    "occurredOn": (ctx.today + timedelta(days=2)).isoformat(),
                    "occurredAtTime": "18:30",
                    "text": "Llamarle para saber por qué ha faltado y cómo está.",
                },
            ),
            queued(
                newer,
                {
                    "kind": "message",
                    "occurredOn": (ctx.today + timedelta(days=1)).isoformat(),
                    "text": "Escribirle para darle la bienvenida al grupo.",
                },
            ),
        ]
    )
    session.flush()
