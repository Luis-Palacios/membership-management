from collections.abc import Collection, Mapping

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from membership_management.data.small_groups.models import SmallGroupRole, SmallGroupRosterPosition
from membership_management.data.small_groups.results import PersonKey

ROLE_ORDER = {SmallGroupRole.LEADER: 0, SmallGroupRole.CO_LEADER: 1, SmallGroupRole.MEMBER: 2}


def get_roster_positions(session: Session, small_group_id: int) -> dict[PersonKey, int]:
    """Map `(type, id)` to its 0-based custom position in `small_group_id`."""
    rows = session.execute(
        select(
            SmallGroupRosterPosition.member_id,
            SmallGroupRosterPosition.guest_id,
            SmallGroupRosterPosition.position,
        ).where(SmallGroupRosterPosition.small_group_id == small_group_id)
    ).all()
    return {
        (("member", row.member_id) if row.member_id is not None else ("guest", row.guest_id)): row.position
        for row in rows
        if row.member_id is not None or row.guest_id is not None
    }


def roster_sort_key(
    positions: Mapping[PersonKey, int],
    *,
    key: PersonKey,
    role: SmallGroupRole,
    name: str,
) -> tuple[bool, int, int, bool, str, int]:
    """Custom position first (unpositioned people after, rule 3), then default role/type/name order."""
    pos = positions.get(key)
    return (
        pos is None,
        pos if pos is not None else 0,
        ROLE_ORDER[role],
        key[0] == "guest",
        name,
        key[1],
    )


def delete_roster_position(
    session: Session,
    small_group_id: int,
    *,
    member_id: int | None = None,
    guest_id: int | None = None,
) -> None:
    """Remove a person's custom position in one group (rule 4). Caller commits."""
    if (member_id is None) == (guest_id is None):
        raise ValueError("Pass exactly one of member_id or guest_id.")
    target = (
        SmallGroupRosterPosition.member_id == member_id
        if member_id is not None
        else SmallGroupRosterPosition.guest_id == guest_id
    )
    session.execute(
        delete(SmallGroupRosterPosition).where(
            SmallGroupRosterPosition.small_group_id == small_group_id,
            target,
        )
    )


def delete_roster_positions_for_member(
    session: Session, member_id: int, small_group_ids: Collection[int]
) -> None:
    """Remove a member's custom positions across the given groups (rule 4). Caller commits."""
    if not small_group_ids:
        return
    session.execute(
        delete(SmallGroupRosterPosition).where(
            SmallGroupRosterPosition.member_id == member_id,
            SmallGroupRosterPosition.small_group_id.in_(small_group_ids),
        )
    )
