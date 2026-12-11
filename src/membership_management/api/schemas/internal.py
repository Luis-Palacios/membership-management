from datetime import time
from typing import Annotated

from pydantic import EmailStr, Field, field_validator

from membership_management.api.schemas.base import CamelModel
from membership_management.api.schemas.members import UserId

# Church ids are slugs ("petra-managua"): the same string auth-server uses for the church.
ChurchId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]


class AcceptedInviteSchema(CamelModel):
    user_id: UserId
    email: EmailStr
    # The church the invite was for: the member is looked up in that church only.
    church_id: ChurchId


class AcceptedInviteResultSchema(CamelModel):
    linked: bool
    member_id: int | None


class ChurchSettingsSchema(CamelModel):
    """`PUT /internal/churches/{id}`: the church's settings (create or update)."""

    timezone: Annotated[str, Field(min_length=1, max_length=64)]
    guest_groups_enabled: bool = False
    report_reminder_day: Annotated[int, Field(ge=1, le=7)] = 6
    report_reminder_time: time = time(8, 0)

    @field_validator("report_reminder_time")
    @classmethod
    def _local_time_only(cls, value: time) -> time:
        # The church's local wall-clock time (HH:MM): an offset would mean something else.
        if value.tzinfo is not None:
            raise ValueError("must be a local time without a UTC offset")
        return value


class ChurchSchema(ChurchSettingsSchema):
    id: str
