from datetime import datetime, time, timedelta

from sqlalchemy import select

from membership_management.data.care.models import (
    CareLogEntry,
    CareLogEntryPerson,
    CareLogKind,
    CareLogStatus,
    CareLogVisibility,
)
from membership_management.data.members.models import Member, MemberSex
from membership_management.data.seed.context import MANAGUA_TZ, SeedContext
from membership_management.data.small_groups.models import (
    GroupAudience,
    SmallGroup,
    SmallGroupMember,
    SmallGroupReport,
    SmallGroupReportAttendance,
    SmallGroupRole,
)
from membership_management.data.small_groups.queries import submitted_report_condition

# The examples need this many of the group's latest reports (and use at most REPORTS_USED of them).
MIN_REPORTS = 5
REPORTS_USED = 6


def seed_insights(ctx: SeedContext) -> None:
    """One person per reason of *People to check on* (insights spec, rules 5-8) in a member group, so the
    page has an example of each however the random seeders fell: `new` (joined 10 days ago, nothing
    noted), `quiet` (comes, nothing noted ever), `noChurch`, `missedMeetings`, and a `missedMeetings`
    already *Checked on* by a done call.

    Adds new members only (with their periods, attendance lines and one care log entry), and draws no
    random numbers, so it can run last without moving anything. Dates are relative to today.
    """
    session, today = ctx.session, ctx.today
    # The member group the examples are set in: the first one with a meeting day (the leaders of the first
    # group are the ones a browser check usually signs in as).
    group = session.scalars(
        select(SmallGroup)
        .where(
            SmallGroup.audience == GroupAudience.MEMBERS,
            SmallGroup.closed_at.is_(None),
            SmallGroup.meeting_day.is_not(None),
        )
        .order_by(SmallGroup.id)
    ).first()
    if group is None:
        return
    reports = list(
        session.scalars(
            select(SmallGroupReport)
            .where(
                SmallGroupReport.small_group_id == group.id,
                SmallGroupReport.held.is_(True),
                submitted_report_condition(),
            )
            .order_by(SmallGroupReport.meeting_date.desc())
            .limit(REPORTS_USED)
        )
    )
    leader = session.scalars(
        select(Member)
        .join(SmallGroupMember, SmallGroupMember.member_id == Member.id)
        .where(
            SmallGroupMember.small_group_id == group.id,
            SmallGroupMember.left_at.is_(None),
            SmallGroupMember.role == SmallGroupRole.LEADER,
        )
    ).first()
    if len(reports) < MIN_REPORTS or leader is None:
        return  # The seeded group has too little history to write the examples on.
    joined_long_ago = reports[-1].meeting_date - timedelta(days=7)

    def person(name: str, sex: MemberSex, joined_at_days_ago: int | None = None) -> Member:
        member = Member(name=name, sex=sex)
        session.add(member)
        session.flush()
        joined = today - timedelta(days=joined_at_days_ago) if joined_at_days_ago else joined_long_ago
        session.add(SmallGroupMember.for_group(group, member_id=member.id, joined_at=joined))
        return member

    def line(
        report: SmallGroupReport,
        member: Member,
        *,
        group_: bool,
        church: bool,
        observation: str | None = None,
    ) -> None:
        session.add(
            SmallGroupReportAttendance(
                report_id=report.id,
                member_id=member.id,
                attended_group=group_,
                attended_church=church,
                observation=observation,
            )
        )

    # New: joined 10 days ago, nothing noted about her yet (no lines: the reports before she joined).
    person("Yessenia Traña Obregón", MemberSex.FEMALE, joined_at_days_ago=10)

    # Not at church the last 5 Sundays though she comes to the group; her leader noted why in one report,
    # so the group listing isn't also "quiet".
    marta = person("Marta Quintanilla Rojas", MemberSex.FEMALE)
    for index, report in enumerate(reports):
        line(
            report,
            marta,
            group_=True,
            church=index >= 5,
            observation="Trabaja los domingos; está buscando otro turno." if index == 1 else None,
        )

    # Quiet: comes every week and has for months, and nothing has ever been noted about her.
    lourdes = person("Lourdes Pastrán Mejía", MemberSex.FEMALE)
    for report in reports:
        line(report, lourdes, group_=True, church=True)

    # Missed the last 4 meetings and nobody has noted anything.
    omar = person("Omar Betanco Salgado", MemberSex.MALE)
    for index, report in enumerate(reports):
        line(report, omar, group_=index >= 4, church=True)

    # Missed the last 3, and his leader called him the day after the latest one: *Checked on*.
    julio = person("Julio Cisneros Ampié", MemberSex.MALE)
    for index, report in enumerate(reports):
        line(report, julio, group_=index >= 3, church=True)
    called_on = reports[0].meeting_date + timedelta(days=1)
    session.add(
        CareLogEntry(
            kind=CareLogKind.CALL,
            status=CareLogStatus.DONE,
            occurred_on=min(called_on, today),
            occurred_at_time=time(18, 0),
            text="Lo llamé: tuvo una semana de trabajo pesada, vendrá el próximo jueves.",
            visibility=CareLogVisibility.LEADERS,
            author_member_id=leader.id,
            author_user_id=f"seed-user-{leader.id}",
            created_at=datetime.combine(min(called_on, today), time(18, 30), MANAGUA_TZ),
            people=[CareLogEntryPerson(member_id=julio.id)],
        )
    )
    session.flush()
