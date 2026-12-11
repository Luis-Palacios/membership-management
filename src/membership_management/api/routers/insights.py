"""Insights (insights spec): read-only pages built from what we already store.

Part 1: `GET /insights/people-to-check-on`. Part 2: `GET /insights/leader-activity` (elders) and
`GET /insights/my-activity` (leaders and deacons). Everything is computed when asked (rule 34); each viewer
counts only the touches they may see (rule 2), so two callers can get different answers about one person."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from membership_management.api.access import SmallGroupScopeDep, viewable_people
from membership_management.api.care_access import CareContextDep
from membership_management.api.church_time import church_timezone, church_today
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, require_permission
from membership_management.api.rate_limit import default_user_rate_limit
from membership_management.api.schemas.insights import (
    ActivityCareLogSchema,
    ActivityCaresSchema,
    ActivityConversationsSchema,
    ActivityGroupRefSchema,
    ActivityLeaderRefSchema,
    ActivityMemberSchema,
    ActivityPlansSchema,
    ActivityReportsSchema,
    ActivitySchema,
    CheckedOnCareLogSchema,
    CheckedOnObservationSchema,
    CheckedOnSchema,
    GroupActivitySchema,
    InsightGroupSchema,
    InsightPersonSchema,
    LastTouchSchema,
    LeaderActivitySchema,
    MissedMeetingsReasonSchema,
    NewReasonSchema,
    NoChurchReasonSchema,
    PeopleReachedSchema,
    PeopleToCheckOnSchema,
    PersonToCheckOnSchema,
    QuietReasonSchema,
    ReasonSchema,
)
from membership_management.api.tenant import get_church_context
from membership_management.data.insights.activity_results import Activity
from membership_management.data.insights.activity_rules import DEFAULT_WEEKS, PERIOD_WEEKS
from membership_management.data.insights.activity_services import leader_activity
from membership_management.data.insights.results import CheckedOn, PersonItem, Reason
from membership_management.data.insights.services import GroupNotReachableError, people_to_check_on

router = APIRouter(
    prefix="/insights",
    tags=["insights"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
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
            church_timezone=church_timezone(),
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


def _weeks(weeks: int) -> int:
    """Rule 22: 4, 8, 12 or 26; anything else is 422 `weeks`."""
    if weeks not in PERIOD_WEEKS:
        raise HTTPException(
            status_code=422, detail=f"weeks must be one of {', '.join(str(w) for w in PERIOD_WEEKS)}."
        )
    return weeks


def _activity(activity: Activity) -> ActivitySchema:
    return ActivitySchema(
        first_day=activity.first_day,
        to=activity.last_day,
        weeks=activity.weeks,
        groups=[
            GroupActivitySchema(
                small_group=ActivityGroupRefSchema(id=g.group_id, name=g.group_name),
                leaders=[
                    ActivityLeaderRefSchema(member_id=x.member_id, name=x.name, role=x.role)
                    for x in g.leaders
                ],
                reports=ActivityReportsSchema(
                    expected=g.reports.expected,
                    filed=g.reports.filed,
                    not_held=g.reports.not_held,
                    not_filed=g.reports.not_filed,
                    median_days_to_submit=g.reports.median_days_to_submit,
                    submitted_within_2_days_share=g.reports.submitted_within_2_days_share,
                    observations_per_report=g.reports.observations_per_report,
                    items_per_report=g.reports.items_per_report,
                ),
                conversations=ActivityConversationsSchema(
                    median_reply_hours=g.conversations.median_reply_hours,
                    unanswered=g.conversations.unanswered,
                ),
                people_reached=PeopleReachedSchema(
                    reached=g.people_reached.reached, roster=g.people_reached.roster
                ),
            )
            for g in activity.groups
        ],
        leaders=[
            LeaderActivitySchema(
                member=ActivityMemberSchema(id=x.member_id, name=x.name),
                group_ids=x.group_ids,
                care_log=ActivityCareLogSchema(
                    wrote=x.wrote,
                    took_part=x.took_part,
                    plans=ActivityPlansSchema(
                        done=x.plans.done, cancelled=x.plans.cancelled, past_due=x.plans.past_due
                    ),
                ),
                conversation_comments=x.conversation_comments,
                cares=ActivityCaresSchema(owned=x.cares_owned, overdue=x.cares_overdue),
            )
            for x in activity.leaders
        ],
    )


@router.get(
    "/leader-activity",
    name="leader_activity",
    description=(
        "Per open group and per leader over the last 4, 8, 12 or 26 weeks: reports filed and how soon, notes "
        "written, care logged, conversation replies, cares owned and the share of people reached. For "
        "`smallGroups: all`. No ranking."
    ),
    dependencies=[Depends(require_permission("smallGroups", "all"))],
)
def get_leader_activity(
    db: MembersSessionDep,
    scope: SmallGroupScopeDep,
    ctx: CareContextDep,
    weeks: Annotated[int, Query()] = DEFAULT_WEEKS,
    group_id: Annotated[int | None, Query(alias="groupId")] = None,
) -> ActivitySchema:
    period_weeks = _weeks(weeks)
    try:
        activity = leader_activity(
            db,
            viewer=ctx.viewer,
            scope=scope,
            observation_groups=ctx.observation_groups,
            today=church_today(),
            church_timezone=church_timezone(),
            weeks=period_weeks,
            group_id=group_id,
        )
    except GroupNotReachableError as exc:
        raise HTTPException(status_code=404, detail="Small group not found.") from exc
    return _activity(activity)


@router.get(
    "/my-activity",
    name="my_activity",
    description=(
        "The same numbers as leader activity, for the groups the caller leads and for the caller only. For "
        "leaders and deacons (`smallGroups: view` scoped to their groups); full roles find themselves on "
        "leader activity."
    ),
    dependencies=[Depends(require_permission("smallGroups", "view"))],
)
def get_my_activity(
    db: MembersSessionDep,
    scope: SmallGroupScopeDep,
    ctx: CareContextDep,
    weeks: Annotated[int, Query()] = DEFAULT_WEEKS,
) -> ActivitySchema:
    # Full roles have no *My activity* (rule 31): 403, before anything else.
    if scope.full:
        raise HTTPException(status_code=403, detail="You don't have permission to do this.")
    period_weeks = _weeks(weeks)
    if ctx.member is None:
        raise HTTPException(status_code=409, detail="Link your account to a member to see your activity.")
    return _activity(
        leader_activity(
            db,
            viewer=ctx.viewer,
            scope=scope,
            observation_groups=ctx.observation_groups,
            today=church_today(),
            church_timezone=church_timezone(),
            weeks=period_weeks,
            only_member_id=ctx.member.id,
        )
    )
