"""Insights (insights spec): read-only pages built from what we already store.

Part 1: `GET /insights/people-to-check-on`. Everything is computed when asked (rule 34); each viewer counts
only the touches they may see (rule 2), so two callers can get different answers about one person."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from membership_management.api.access import SmallGroupScopeDep, viewable_people
from membership_management.api.care_access import CareContextDep
from membership_management.api.church_time import church_today
from membership_management.api.config import api_settings
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, require_permission
from membership_management.api.rate_limit import default_user_rate_limit
from membership_management.api.schemas.insights import (
    CheckedOnCareLogSchema,
    CheckedOnObservationSchema,
    CheckedOnSchema,
    InsightGroupSchema,
    InsightPersonSchema,
    LastTouchSchema,
    MissedMeetingsReasonSchema,
    NewReasonSchema,
    NoChurchReasonSchema,
    PeopleToCheckOnSchema,
    PersonToCheckOnSchema,
    QuietReasonSchema,
    ReasonSchema,
)
from membership_management.data.insights.results import CheckedOn, PersonItem, Reason
from membership_management.data.insights.services import GroupNotReachableError, people_to_check_on

router = APIRouter(
    prefix="/insights",
    tags=["insights"],
    dependencies=[Depends(get_current_claims), Depends(default_user_rate_limit)],
)


def _required(value: date | None) -> date:
    if value is None:  # the service sets it for the reason's kind
        raise ValueError("a reason is missing its date")
    return value


def _reason(reason: Reason) -> ReasonSchema:
    match reason.kind:
        case "missedMeetings":
            return MissedMeetingsReasonSchema(
                group_id=reason.group_id,
                count=reason.count or 0,
                last_attended=reason.last_attended,
                latest_missed=_required(reason.latest_missed),
            )
        case "noChurch":
            return NoChurchReasonSchema(group_id=reason.group_id, sundays=reason.sundays or 0)
        case "new":
            return NewReasonSchema(group_id=reason.group_id, joined_at=_required(reason.joined_at))
        case "quiet":
            return QuietReasonSchema(group_id=reason.group_id, days_since_touch=reason.days_since_touch)


def _checked_on(checked: CheckedOn | None) -> CheckedOnSchema | None:
    if checked is None:
        return None
    if checked.via == "careLog" and checked.entry_id is not None:
        return CheckedOnCareLogSchema(
            entry_id=checked.entry_id,
            date=checked.date,
            kind=checked.kind or "",
            by_name=checked.by_name or "",
        )
    if checked.report_id is not None:
        return CheckedOnObservationSchema(report_id=checked.report_id, date=checked.date)
    return None


def _item(item: PersonItem, can_open: bool) -> PersonToCheckOnSchema:
    kind, person_id = item.person
    return PersonToCheckOnSchema(
        person=InsightPersonSchema(kind=kind, id=person_id, name=item.name, can_open=can_open),
        groups=[InsightGroupSchema(id=g.id, name=g.name) for g in item.groups],
        reasons=[_reason(r) for r in item.reasons],
        last_touch=LastTouchSchema(date=item.last_touch.date, kind=item.last_touch.kind)
        if item.last_touch
        else None,
        checked_on=_checked_on(item.checked_on),
    )


@router.get(
    "/people-to-check-on",
    name="people_to_check_on",
    description=(
        "People who may need a call or a visit: missed meetings, no church, new and not yet noted, or quiet. "
        "Open rows first, then the ones already checked on. Only what the caller can see counts."
    ),
    dependencies=[Depends(require_permission("smallGroups", "view"))],
)
def get_people_to_check_on(
    db: MembersSessionDep,
    scope: SmallGroupScopeDep,
    ctx: CareContextDep,
    group_id: Annotated[int | None, Query(alias="groupId")] = None,
) -> PeopleToCheckOnSchema:
    try:
        result = people_to_check_on(
            db,
            viewer=ctx.viewer,
            scope=scope,
            observation_groups=ctx.observation_groups,
            today=church_today(),
            church_timezone=api_settings.church_timezone,
            group_id=group_id,
        )
    except GroupNotReachableError as exc:
        raise HTTPException(status_code=404, detail="Small group not found.") from exc
    viewable = viewable_people(
        db, ctx.claims, [i.person for i in result.items], ctx.member_scope, ctx.guest_scope
    )
    return PeopleToCheckOnSchema(
        today=result.today,
        items=[_item(i, i.person in viewable) for i in result.items],
        open_count=result.open_count,
        checked_count=result.checked_count,
    )
