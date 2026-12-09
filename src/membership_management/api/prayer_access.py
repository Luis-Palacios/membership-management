"""What prayer requests need to know about the caller: permissions and the groups their member leads."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from membership_management.api.access import (
    GuestScope,
    GuestScopeDep,
    MemberScope,
    MemberScopeDep,
    OptionalSmallGroupScopeDep,
)
from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import AuthClaims, CurrentClaimsDep, has_permission
from membership_management.data.members.models import Member
from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.small_groups.access_rules import SmallGroupScope
from membership_management.data.small_groups.services import get_led_small_group_ids


def prayer_viewer(db: Session, claims: AuthClaims, member_id: int | None) -> PrayerViewer:
    """The caller as the access function sees them (`member_id` is their linked member's, if any). The
    led groups are looked up on every request, so a leader who steps down loses the group's requests on
    the next one (rule 19); nothing is queried for a caller who can't view requests."""
    can_view = has_permission(claims, "prayerRequest", "view")
    led = get_led_small_group_ids(db, member_id) if member_id is not None and can_view else frozenset()
    return PrayerViewer(
        user_id=claims.sub,
        member_id=member_id,
        sees_all=has_permission(claims, "prayerRequest", "all"),
        can_view=can_view,
        can_update=has_permission(claims, "prayerRequest", "update"),
        led_group_ids=led,
    )


@dataclass(frozen=True)
class PrayerContext:
    """The caller for everything a request's schema needs: the access viewer, who they may open as a
    tagged person (the chips), and the report groups they can open (the *source* link)."""

    claims: AuthClaims
    member: Member | None
    viewer: PrayerViewer
    member_scope: MemberScope
    guest_scope: GuestScope
    group_scope: SmallGroupScope | None


def get_prayer_context(
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    member: CurrentMemberDep,
    member_scope: MemberScopeDep,
    guest_scope: GuestScopeDep,
    group_scope: OptionalSmallGroupScopeDep,
) -> PrayerContext:
    viewer = prayer_viewer(db, claims, member.id if member is not None else None)
    return PrayerContext(claims, member, viewer, member_scope, guest_scope, group_scope)


PrayerContextDep = Annotated[PrayerContext, Depends(get_prayer_context)]
