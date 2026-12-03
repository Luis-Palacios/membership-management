from datetime import datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select

from membership_management.data.care.models import (
    CareCase,
    CareCaseEvent,
    CareCaseOwner,
    CareCasePerson,
    CareCaseRead,
    CareEventKind,
    CareLogEntry,
    CareLogEntryPerson,
    CareLogKind,
    CareLogStatus,
    CareStatus,
    CareVisibility,
)
from membership_management.data.members.models import Member, MemberSex, MemberStatus
from membership_management.data.seed.care import STORY_GROUP, _elders
from membership_management.data.seed.context import MANAGUA_TZ, SeedContext
from membership_management.data.small_groups.models import SmallGroup, SmallGroupMember, SmallGroupRole

Who = tuple[int, str]  # (member id, user id)


def seed_cares(ctx: SeedContext) -> None:
    """The cares of the design canvas (care spec, Part 2), on the seeded data, after the care log:
    *Support for Marisol and her daughter* (urgent, overdue, `private`, an elder and her group's leader
    own it, with a prayer summary), *Lucía stepping back as co-leader* (due today, `peoplesLeaders`, an
    elder and Andrea own it; three of the care log's entries about her are moved inside), *Carmen's
    mother in the hospital* (no
    owner, started by the leader), *José's job search* (`allLeaders`, a leader owns it, prayer summary),
    *Rojas family* (monitoring) and *Teresa's surgery* (closed with a note).

    Draws no random numbers and writes cares only (plus the three moved entries' `care_case_id`), so it
    runs last. The people are members of the story's group (the care log's story group), the made-up elders
    and leaders are the care log seeder's (`seed-elder-N`, `seed-user-<member id>`). Dates are relative to
    today.
    """
    session = ctx.session
    group = session.scalars(select(SmallGroup).where(SmallGroup.name == STORY_GROUP)).one_or_none()
    if group is None:
        return
    leader_id = session.scalars(
        select(SmallGroupMember.member_id).where(
            SmallGroupMember.small_group_id == group.id,
            SmallGroupMember.left_at.is_(None),
            SmallGroupMember.role == SmallGroupRole.LEADER,
        )
    ).first()
    # Lucía is the member the most care log entries are about.
    lucia_id = session.scalars(
        select(CareLogEntryPerson.member_id)
        .where(CareLogEntryPerson.member_id.is_not(None))
        .group_by(CareLogEntryPerson.member_id)
        .order_by(func.count().desc(), CareLogEntryPerson.member_id)
    ).first()
    if leader_id is None or lucia_id is None:
        return
    elder_member, elder_user = _elders(ctx)[0]
    elder: Who = (elder_member, elder_user)
    leader: Who = (leader_id, f"seed-user-{leader_id}")
    andrea_id = session.scalars(
        select(SmallGroupMember.member_id)
        .where(
            SmallGroupMember.left_at.is_(None),
            SmallGroupMember.role != SmallGroupRole.MEMBER,
            SmallGroupMember.member_id.not_in([leader_id, elder_member, lucia_id]),
        )
        .order_by(SmallGroupMember.member_id)
    ).first()
    andrea: Who = (andrea_id, f"seed-user-{andrea_id}") if andrea_id is not None else leader

    taken = {leader_id, elder_member, lucia_id, andrea[0]}
    candidates = list(
        session.scalars(
            select(Member)
            .join(SmallGroupMember, SmallGroupMember.member_id == Member.id)
            .where(
                SmallGroupMember.small_group_id == group.id,
                SmallGroupMember.left_at.is_(None),
                SmallGroupMember.role == SmallGroupRole.MEMBER,
                Member.status == MemberStatus.ACTIVE,
                Member.id.not_in(taken),
            )
            .order_by(Member.sex == MemberSex.FEMALE, Member.id)
        )
    )
    if len(candidates) < 5:
        extra = session.scalars(
            select(Member)
            .where(
                Member.status == MemberStatus.ACTIVE,
                Member.id.not_in([m.id for m in candidates] + list(taken)),
            )
            .order_by(Member.id)
            .limit(5 - len(candidates))
        )
        candidates.extend(extra)
    if len(candidates) < 5:
        return
    marisol, carmen, jose, teresa, rojas = candidates[:5]
    lucia = session.get(Member, lucia_id)
    if lucia is None:
        return
    today = ctx.today

    def at(day: int, hour: int) -> datetime:
        return datetime.combine(today + timedelta(days=day), time(hour, 0), MANAGUA_TZ)

    def make(
        title: str,
        description: str,
        people: list[Member],
        *,
        visibility: CareVisibility,
        status: CareStatus,
        created_day: int,
        started_by: Who,
        owners: list[Who],
        check_in: int | None,
        urgent: bool = False,
        prayer: str | None = None,
        others: str | None = None,
    ) -> CareCase:
        care = CareCase(
            title=title,
            description=description,
            others=others,
            status=status,
            urgent=urgent,
            visibility=visibility,
            next_check_in_on=today + timedelta(days=check_in) if check_in is not None else None,
            prayer_summary=prayer,
            prayer_summary_by_member_id=owners[0][0] if prayer and owners else None,
            prayer_summary_at=at(created_day + 1, 10) if prayer else None,
            started_by_user_id=started_by[1],
            started_by_member_id=started_by[0],
            created_at=at(created_day, 9),
            last_activity_at=at(created_day, 9),
            last_activity_by_user_id=started_by[1],
            people=[CareCasePerson(member_id=m.id) for m in people],
            owners=[
                CareCaseOwner(
                    member_id=member_id,
                    user_id=user_id,
                    added_by_user_id=started_by[1],
                    added_at=at(created_day, 9),
                )
                for member_id, user_id in owners
            ],
        )
        session.add(care)
        session.flush()
        event(care, CareEventKind.STARTED, {"linkId": None, "entryId": None}, started_by, created_day, 9)
        for member_id, user_id in owners:
            owner = session.get(Member, member_id)
            name = owner.name if owner is not None else ""
            data = {"action": "added", "memberId": member_id, "name": name}
            event(care, CareEventKind.OWNERS, data, started_by, created_day, 9)
        return care

    def event(
        care: CareCase, kind: CareEventKind, data: dict[str, Any], by: Who, day: int, hour: int
    ) -> None:
        when = at(day, hour)
        session.add(
            CareCaseEvent(
                care_case_id=care.id,
                kind=kind,
                data=data,
                by_user_id=by[1],
                by_member_id=by[0],
                created_at=when,
            )
        )
        if when > care.last_activity_at:
            care.last_activity_at = when
            care.last_activity_by_user_id = by[1]

    def note(care: CareCase, text: str, by: Who, day: int, *, kind: CareLogKind = CareLogKind.NOTE) -> None:
        when = at(day, 15)
        session.add(
            CareLogEntry(
                kind=kind,
                status=CareLogStatus.DONE,
                occurred_on=today + timedelta(days=day),
                text=text,
                visibility=None,
                care_case_id=care.id,
                author_member_id=by[0],
                author_user_id=by[1],
                created_at=when,
                people=[],
            )
        )
        if when > care.last_activity_at:
            care.last_activity_at = when
            care.last_activity_by_user_id = by[1]

    # Marisol: urgent, overdue, private.
    care = make(
        f"Apoyo a {first(marisol)} y su hija",
        "Situación familiar difícil. Procurar que no esté sola y acompañarla en lo que decida.",
        [marisol],
        visibility=CareVisibility.PRIVATE,
        status=CareStatus.OPEN,
        created_day=-20,
        started_by=elder,
        owners=[elder, leader],
        check_in=-3,
        urgent=True,
        prayer=f"Oren por {first(marisol)} y su familia: una temporada muy dura.",
        others="su hija, 15 años",
    )
    event(care, CareEventKind.URGENT, {"urgent": True}, elder, -14, 11)
    event(care, CareEventKind.PRAYER, {"action": "shared"}, elder, -19, 10)
    note(care, "Hablamos con ella después del servicio. Pidió discreción.", leader, -10)
    note(care, "Llamada breve: está agotada pero aceptó que la visitemos.", elder, -4, kind=CareLogKind.CALL)
    session.add(CareCaseRead(care_case_id=care.id, user_id=elder[1], last_read_at=care.last_activity_at))

    # Lucía: due today; three of her care log entries move inside.
    care = make(
        f"{first(lucia)} deja la colíder del grupo",
        "Quiere dar un paso al costado. Acompañarla en la decisión y en la transición del grupo.",
        [lucia],
        visibility=CareVisibility.PEOPLES_LEADERS,
        status=CareStatus.OPEN,
        created_day=-30,
        started_by=leader,
        owners=[elder, andrea],
        check_in=0,
    )
    moved = session.scalars(
        select(CareLogEntry)
        .join(CareLogEntryPerson, CareLogEntryPerson.entry_id == CareLogEntry.id)
        .where(CareLogEntryPerson.member_id == lucia_id, CareLogEntry.care_case_id.is_(None))
        .order_by(CareLogEntry.id)
        .limit(3)
    ).all()
    for entry in moved:
        before = entry.visibility
        entry.care_case_id = care.id
        entry.visibility = None
        event(
            care,
            CareEventKind.ENTRY_MOVED,
            {"entryId": entry.id, "visibilityBefore": before.value if before is not None else None},
            leader,
            -9,
            12,
        )

    # Carmen: no owner, started by the leader.
    make(
        f"La mamá de {first(carmen)} en el hospital",
        "Ingresó el lunes. Falta alguien que se encargue de acompañarla.",
        [carmen],
        visibility=CareVisibility.PEOPLES_LEADERS,
        status=CareStatus.OPEN,
        created_day=-2,
        started_by=leader,
        owners=[],
        check_in=5,
    )

    # José: shared with every leader, a prayer line.
    care = make(
        f"La búsqueda de trabajo de {first(jose)}",
        "Lleva tres meses sin empleo. Compartirlo con los líderes por si alguien conoce una oportunidad.",
        [jose],
        visibility=CareVisibility.ALL_LEADERS,
        status=CareStatus.OPEN,
        created_day=-12,
        started_by=andrea,
        owners=[andrea],
        check_in=10,
        prayer=f"Oren por el trabajo de {first(jose)}.",
    )
    note(care, "Le pasé el contacto de una empresa de mantenimiento.", andrea, -6)

    # Rojas family: monitoring.
    care = make(
        f"Familia {rojas.name.split()[-1]}",
        "La crisis pasó, seguimos de cerca cómo les va.",
        [rojas],
        visibility=CareVisibility.PEOPLES_LEADERS,
        status=CareStatus.MONITORING,
        created_day=-60,
        started_by=elder,
        owners=[elder],
        check_in=25,
    )
    event(
        care,
        CareEventKind.STATUS,
        {"from": "open", "to": "monitoring", "nextCheckInOn": str(today + timedelta(days=25))},
        elder,
        -15,
        10,
    )

    # Teresa: closed with a note.
    care = make(
        f"La cirugía de {first(teresa)}",
        "Cirugía programada; acompañar a la familia durante la recuperación.",
        [teresa],
        visibility=CareVisibility.PEOPLES_LEADERS,
        status=CareStatus.OPEN,
        created_day=-90,
        started_by=elder,
        owners=[elder],
        check_in=1,
    )
    closed_at = at(-40, 16)
    care.status = CareStatus.CLOSED
    care.next_check_in_on = None
    care.closed_at = closed_at
    care.closed_by_user_id = elder[1]
    care.closing_note = "Se recuperó bien y volvió al grupo. Cerramos el acompañamiento."
    event(care, CareEventKind.CLOSED, {"note": care.closing_note}, elder, -40, 16)
    session.flush()


def first(member: Member) -> str:
    return member.name.split()[0]


__all__ = ["seed_cares"]
