from collections.abc import Collection
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import AuthClaims, CurrentClaimsDep, has_permission
from membership_management.data.guests.lookup_services import (
    get_led_open_guest_group_ids,
    guests_in_groups,
    is_guest_in_groups,
)
from membership_management.data.members.models import Member
from membership_management.data.members.services import (
    is_member_active_in_open_groups,
    members_active_in_open_groups,
)
from membership_management.data.small_groups.access_rules import (
    SmallGroupScope,
    can_read_group_conversations,
    small_group_scope_for,
)
from membership_management.data.small_groups.models import (
    ConversationSide,
    ReportStatus,
    SmallGroupReport,
    SmallGroupRole,
)
from membership_management.data.small_groups.results import DraftViewer, PersonKey
from membership_management.data.small_groups.services import (
    can_see_draft,
    get_active_membership,
    get_led_small_group_ids,
)
from membership_management.data.tenancy import current_church


def _small_group_scope(claims: AuthClaims, member: Member | None, db: Session) -> SmallGroupScope | None:
    """The caller's scope by the shared rule (`small_group_scope_for`). The led groups are only looked up
    when they matter: a full scope, or no `smallGroups: view`, needs no query, as before."""
    member_id = member.id if member is not None else None
    needs_led = (
        member_id is not None
        and has_permission(claims, "smallGroups", "view")
        and not has_permission(claims, "smallGroups", "all")
    )
    led = get_led_small_group_ids(db, member_id) if needs_led else frozenset()
    return small_group_scope_for(claims.perms, led, member_id)


def get_small_group_scope(
    claims: CurrentClaimsDep, member: CurrentMemberDep, db: MembersSessionDep
) -> SmallGroupScope:
    """The caller's small group scope; 403 without `smallGroups: view`."""
    scope = _small_group_scope(claims, member, db)
    if scope is None:
        raise HTTPException(status_code=403, detail="You don't have permission to do this.")
    return scope


SmallGroupScopeDep = Annotated[SmallGroupScope, Depends(get_small_group_scope)]


def get_optional_small_group_scope(
    claims: CurrentClaimsDep, member: CurrentMemberDep, db: MembersSessionDep
) -> SmallGroupScope | None:
    """Like `get_small_group_scope`, but None instead of 403 for callers outside the small group routes."""
    return _small_group_scope(claims, member, db)


OptionalSmallGroupScopeDep = Annotated[SmallGroupScope | None, Depends(get_optional_small_group_scope)]


def draft_viewer(db: Session, scope: SmallGroupScope) -> DraftViewer:
    """A full scope is not leading a group (report auto-save rule 14), so it looks up what the caller's
    member really leads; a scoped caller's groups are already that."""
    if not scope.full:
        return DraftViewer(scope.member_id, scope.group_ids)
    led = get_led_small_group_ids(db, scope.member_id) if scope.member_id is not None else frozenset()
    return DraftViewer(scope.member_id, led)


def report_visible_to(report: SmallGroupReport, scope: SmallGroupScope, viewer: DraftViewer) -> bool:
    """A submitted report goes by the scope. A draft goes by its own rule (report auto-save rule 14), which
    is narrower for full roles and wider for someone who started it and no longer leads the group."""
    if report.status == ReportStatus.DRAFT:
        return can_see_draft(report, viewer)
    return scope.includes(report.small_group_id)


@dataclass(frozen=True)
class MemberScope:
    """Which members the caller may see and edit (rule 3).

    `full` is `members: all`. Without it: members with an active membership in an open group of
    the caller's small group scope, `group_ids` (`None` when that scope is every group; empty
    without `smallGroups: view`). Former members and members of closed groups are out.
    """

    full: bool
    group_ids: frozenset[int] | None

    def includes(self, db: Session, member_id: int) -> bool:
        return self.full or is_member_active_in_open_groups(db, member_id, self.group_ids)


def get_member_scope(
    claims: CurrentClaimsDep, member: CurrentMemberDep, db: MembersSessionDep
) -> MemberScope:
    if has_permission(claims, "members", "all"):
        return MemberScope(full=True, group_ids=None)
    group_scope = _small_group_scope(claims, member, db)
    if group_scope is None:
        return MemberScope(full=False, group_ids=frozenset())
    return MemberScope(full=False, group_ids=None if group_scope.full else group_scope.group_ids)


MemberScopeDep = Annotated[MemberScope, Depends(get_member_scope)]


@dataclass(frozen=True)
class GuestScope:
    """Which guests the caller may see and edit (guest-small-groups rule 17).

    `full` is `guests: all`. Otherwise: guests with an open period in an open guest group the caller
    leads or co-leads today (`group_ids`; computed for everyone with a linked member, since it also
    says which groups' observations a caller leads). Leading only member groups, or a guest group that
    has closed, gives nothing. Permissions say what the caller may do, this says on which guests.
    """

    full: bool
    group_ids: frozenset[int]

    def includes(self, db: Session, guest_id: int) -> bool:
        return self.full or is_guest_in_groups(db, guest_id, self.group_ids)

    @property
    def can_search(self) -> bool:
        """Search is church-wide but only for who leads at least one open guest group (or has `all`)."""
        return self.full or bool(self.group_ids)


def get_guest_scope(claims: CurrentClaimsDep, member: CurrentMemberDep, db: MembersSessionDep) -> GuestScope:
    group_ids = get_led_open_guest_group_ids(db, member.id) if member is not None else frozenset()
    return GuestScope(full=has_permission(claims, "guests", "all"), group_ids=group_ids)


GuestScopeDep = Annotated[GuestScope, Depends(get_guest_scope)]


def viewable_people(
    db: Session,
    claims: AuthClaims,
    people: Collection[PersonKey],
    member_scope: MemberScope,
    guest_scope: GuestScope,
) -> frozenset[PersonKey]:
    """Report tags rule 12: those of `people` whose page the caller may open, in two queries at most.

    The member page is `members: view` plus the members scope; the guest page `guests: view` plus the
    guests scope. Computed once per response for everyone on it, not per segment.
    """
    member_ids = frozenset(person_id for kind, person_id in people if kind == "member")
    guest_ids = frozenset(person_id for kind, person_id in people if kind == "guest")
    members: frozenset[int] = frozenset()
    if member_ids and has_permission(claims, "members", "view"):
        members = (
            member_ids
            if member_scope.full
            else members_active_in_open_groups(db, member_ids, member_scope.group_ids)
        )
    guests: frozenset[int] = frozenset()
    if guest_ids and has_permission(claims, "guests", "view"):
        guests = guest_ids if guest_scope.full else guests_in_groups(db, guest_ids, guest_scope.group_ids)
    return frozenset({("member", i) for i in members} | {("guest", i) for i in guests})


_OWN_ROW = "Ask an admin or elder to change your own role in this group."
_LEADERSHIP = "Only admins and elders can change who leads a group."


def _can_set_leader(claims: AuthClaims) -> bool:
    return has_permission(claims, "smallGroups", "setLeader")


def ensure_caller_can_add_member(claims: AuthClaims, role: SmallGroupRole) -> None:
    """Rule 9: adding a leader needs `smallGroups: setLeader`."""
    if role == SmallGroupRole.LEADER and not _can_set_leader(claims):
        raise HTTPException(status_code=403, detail=_LEADERSHIP)


def ensure_caller_can_change_member(
    db: MembersSessionDep,
    claims: AuthClaims,
    scope: SmallGroupScope,
    small_group_id: int,
    member_id: int,
    new_role: SmallGroupRole | None,
) -> None:
    """Rule 9 for change/remove (`new_role=None` means remove).

    Without `smallGroups: all`, not your own row. Without `smallGroups: setLeader`, never to or from
    leader. Order: own row, then leadership. A target with no active membership passes so the
    service answers 404.
    """
    if not scope.full and member_id == scope.member_id:
        raise HTTPException(status_code=403, detail=_OWN_ROW)
    if _can_set_leader(claims):
        return
    if new_role == SmallGroupRole.LEADER:
        raise HTTPException(status_code=403, detail=_LEADERSHIP)
    target = get_active_membership(db, small_group_id, member_id)
    if target is not None and target.role == SmallGroupRole.LEADER:
        raise HTTPException(status_code=403, detail=_LEADERSHIP)


def sees_all_observations(claims: AuthClaims) -> bool:
    return has_permission(claims, "smallGroupReports", "viewObservations")


def leads_group(scope: SmallGroupScope, small_group_id: int) -> bool:
    """Reports are only fetched inside the scope, so a non-full caller here leads (or led) the group."""
    return scope.includes(small_group_id)


def comment_side(claims: AuthClaims) -> ConversationSide:
    """Rule 6: `elders` with `smallGroups: all`, else `leaders`. Stored on the comment when written."""
    return "elders" if has_permission(claims, "smallGroups", "all") else "leaders"


def conversation_access(report: SmallGroupReport, claims: AuthClaims, scope: SmallGroupScope) -> None:
    """Rule 3 by the shared rule (`can_read_group_conversations`). 404 outside the scope, 403 outside
    the audience."""
    if not scope.includes(report.small_group_id):
        raise HTTPException(status_code=404, detail=f"Small group report with ID {report.id} not found.")
    if not can_read_group_conversations(claims.perms, scope, report.small_group_id):
        raise HTTPException(status_code=403, detail="You don't have permission to do this.")


def conversation_group_ids(claims: AuthClaims, scope: SmallGroupScope | None) -> frozenset[int] | None:
    """The groups whose conversations the caller may see, by the same rule as `conversation_access`:
    None = every group, else exactly these ids."""
    if scope is None:
        return frozenset()
    if scope.full:
        # A full scope reads every group or none (the rule doesn't look at the id): ask once.
        return None if can_read_group_conversations(claims.perms, scope, small_group_id=0) else frozenset()
    return frozenset(g for g in scope.group_ids if can_read_group_conversations(claims.perms, scope, g))


def ensure_watch_audience(claims: AuthClaims, scope: SmallGroupScope | None) -> None:
    """Rules 18 and 21: only the full-scope observation audience watches groups, so only they see or
    change watching. The same shared rule as reading (a full scope that may read every group's
    conversations); 403 for everyone else, leaders included (they have no watch setting)."""
    if (
        scope is None
        or not scope.full
        or not can_read_group_conversations(claims.perms, scope, small_group_id=0)
    ):
        raise HTTPException(status_code=403, detail="You don't have permission to do this.")


def ensure_guest_groups_enabled() -> None:
    """Rule 1: creating a guest group or a guest is 409 while the setting is off. Reading is never blocked."""
    if not current_church().guest_groups_enabled:
        raise HTTPException(
            status_code=409, detail="Guests can't be created while guest groups are off for this church."
        )
