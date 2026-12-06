from datetime import datetime, time, timedelta
from typing import NamedTuple

from sqlalchemy import select

from membership_management.data.care.models import (
    CareLogConversation,
    CareLogConversationComment,
    CareLogConversationRead,
    CareLogEntry,
    CareLogKind,
    CareLogStatus,
    CareLogVisibility,
)
from membership_management.data.seed.care import _elders, _entry
from membership_management.data.seed.context import MANAGUA_TZ, SeedContext
from membership_management.data.small_groups.models import ConversationSide


class _Comment(NamedTuple):
    side: ConversationSide
    member_id: int
    user_id: str
    day: int  # relative to today
    hour: int
    body: str


def seed_care_conversations(ctx: SeedContext) -> None:
    """Care-sharing Part 2: care log conversations, outside any care.

    A visit the care story's leader wrote about the same member, with the leader's question and an elder's
    answer (open, the leader has a reply to read). When another done entry outside a care by a seeded
    user exists, it also gets a resolved exchange. Adds one entry and draws no random numbers, so nothing
    seeded before changes. The users are the made-up ones of the care seeders (`seed-elder-N`,
    `seed-user-<member id>`): no auth-server account matches them.
    Skipped when the care log story wasn't seeded.
    """
    session = ctx.session
    base = session.scalars(
        select(CareLogEntry)
        .where(
            CareLogEntry.kind == CareLogKind.MESSAGE,
            CareLogEntry.status == CareLogStatus.DONE,
            CareLogEntry.author_user_id.like("seed-user-%"),
        )
        .order_by(CareLogEntry.id)
    ).first()
    if base is None or not base.people or base.people[0].member_id is None:
        return
    elder_member, elder_user = _elders(ctx)[0]
    leader_member, leader_user = base.author_member_id, base.author_user_id
    visit = _entry(
        kind=CareLogKind.VISIT,
        status=CareLogStatus.DONE,
        occurred_on=ctx.today - timedelta(days=2),
        text="La visité en su casa con otra hermana. Nos contó cómo van las cosas con su familia.",
        visibility=CareLogVisibility.LEADERS,
        author=(leader_member, leader_user),
        people=[("member", base.people[0].member_id)],
        created_at=_at(ctx, -2, 17),
    )
    session.add(visit)
    session.flush()
    _thread(
        ctx,
        visit,
        [
            _Comment(
                "leaders",
                leader_member,
                leader_user,
                -2,
                18,
                "¿Les parece bien que la acompañemos más de cerca?",
            ),
            _Comment(
                "elders", elder_member, elder_user, -1, 9, "Sí. Hablemos el domingo y vemos quién la visita."
            ),
        ],
        resolved_by=None,
    )
    other = session.scalars(
        select(CareLogEntry)
        .where(
            CareLogEntry.status == CareLogStatus.DONE,
            CareLogEntry.id != visit.id,
            CareLogEntry.care_case_id.is_(None),
            CareLogEntry.author_user_id.like("seed-user-%"),
        )
        .order_by(CareLogEntry.id)
    ).first()
    if other is not None:
        author, user = other.author_member_id, other.author_user_id
        _thread(
            ctx,
            other,
            [
                _Comment(
                    "leaders",
                    author,
                    user,
                    -4,
                    19,
                    "Quedó en venir al grupo. ¿Alguien pasa por él el jueves?",
                ),
                _Comment("elders", elder_member, elder_user, -4, 21, "Yo paso por él. Gracias por avisar."),
            ],
            resolved_by=(elder_member, elder_user),
        )
    session.flush()


def _at(ctx: SeedContext, day: int, hour: int) -> datetime:
    return datetime.combine(ctx.today + timedelta(days=day), time(hour, 0), MANAGUA_TZ)


def _thread(
    ctx: SeedContext,
    entry: CareLogEntry,
    comments: list[_Comment],
    *,
    resolved_by: tuple[int, str] | None,
) -> None:
    """One thread on `entry`, oldest comment first. Each author has read it up to their own newest comment,
    so whoever wrote last is up to date and the other side has something unread."""
    session = ctx.session
    first, last = comments[0], comments[-1]
    last_at = _at(ctx, last.day, last.hour)
    conversation = CareLogConversation(
        care_log_entry_id=entry.id,
        status="open",
        created_by_user_id=first.user_id,
        created_at=_at(ctx, first.day, first.hour),
        last_comment_at=last_at,
        last_comment_side=last.side,
        last_comment_user_id=last.user_id,
        last_activity_at=last_at,
    )
    if resolved_by is not None:
        conversation.status = "resolved"
        conversation.resolved_by_member_id, conversation.resolved_by_user_id = resolved_by
        conversation.resolved_at = last_at + timedelta(hours=1)
    session.add(conversation)
    session.flush()
    session.add_all(
        CareLogConversationComment(
            conversation_id=conversation.id,
            author_user_id=c.user_id,
            author_member_id=c.member_id,
            side=c.side,
            body=c.body,
            created_at=_at(ctx, c.day, c.hour),
        )
        for c in comments
    )
    newest_read = {c.user_id: _at(ctx, c.day, c.hour) for c in comments}
    session.add_all(
        CareLogConversationRead(user_id=user_id, conversation_id=conversation.id, last_read_at=read_at)
        for user_id, read_at in newest_read.items()
    )
    session.flush()
