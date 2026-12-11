import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path

from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.config import api_settings
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.schemas.internal import (
    AcceptedInviteResultSchema,
    AcceptedInviteSchema,
    ChurchId,
    ChurchSchema,
    ChurchSettingsSchema,
)
from membership_management.data.churches.services import InvalidTimezoneError, get_church, upsert_church
from membership_management.data.members.services import link_member_by_accepted_invite
from membership_management.data.tenancy import ChurchContext, use_church


def require_internal_token(x_internal_token: Annotated[str | None, Header()] = None) -> None:
    """Service-to-service auth: the shared INTERNAL_API_TOKEN, not a user JWT."""
    expected = api_settings.internal_api_token.get_secret_value() if api_settings.internal_api_token else ""
    if not expected:
        # Disabled (local only; config requires the token elsewhere).
        raise HTTPException(status_code=404, detail="Not Found")
    if x_internal_token is None or not secrets.compare_digest(x_internal_token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid internal token")


# Outside the JWT-protected routers and hidden from OpenAPI. Per-IP rate limiting is the edge's job;
# the shared secret is the control here.
router = APIRouter(
    prefix="/internal",
    include_in_schema=False,
    dependencies=[Depends(require_internal_token)],
)


@router.put("/churches/{church_id}", name="put_church")
def put_church(
    church_id: Annotated[ChurchId, Path()], body: ChurchSettingsSchema, db: MembersSessionDep
) -> ChurchSchema:
    """Create the church or update its settings: how a new church gets its row (rule 20) before anyone
    in it can use the API (until then its requests are 409 `church_not_set_up`)."""
    try:
        church = upsert_church(
            db,
            church_id,
            timezone=body.timezone,
            guest_groups_enabled=body.guest_groups_enabled,
            report_reminder_day=body.report_reminder_day,
            report_reminder_time=body.report_reminder_time,
        )
    except InvalidTimezoneError as exc:
        db.rollback()
        raise CodedHTTPError(400, f"'{body.timezone}' is not an IANA timezone.", "invalid_timezone") from exc
    db.commit()
    return ChurchSchema(
        id=church.id,
        timezone=church.timezone,
        guest_groups_enabled=church.guest_groups_enabled,
        report_reminder_day=church.report_reminder_day,
        report_reminder_time=church.report_reminder_time,
    )


@router.post("/member-links/accepted-invite", name="accepted_invite")
def post_accepted_invite(body: AcceptedInviteSchema, db: MembersSessionDep) -> AcceptedInviteResultSchema:
    church = get_church(db, body.church_id)
    if church is None:
        raise CodedHTTPError(409, "This church isn't set up here yet.", "church_not_set_up")
    # The member is looked up in the invite's church only; the same email in another church is another
    # person.
    with use_church(ChurchContext.of(church)):
        member_id = link_member_by_accepted_invite(db, body.user_id, body.email)
    return AcceptedInviteResultSchema(linked=member_id is not None, member_id=member_id)
