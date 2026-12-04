"""Insights as the API sends them (insights spec, Contracts). Exact shapes: `docs/INSIGHTS-API-HANDOFF.md`."""

from datetime import date
from typing import Annotated, Literal

from pydantic import Field

from membership_management.api.schemas.base import CamelModel
from membership_management.data.care.models import CareLogKind


class InsightPersonSchema(CamelModel):
    kind: Literal["member", "guest"]
    id: int
    name: str
    # The viewer may open the person's page (report tags rule 12).
    can_open: bool


class InsightGroupSchema(CamelModel):
    id: int
    name: str


class MissedMeetingsReasonSchema(CamelModel):
    kind: Literal["missedMeetings"] = "missedMeetings"
    group_id: int
    count: int
    # null: hasn't come since joining.
    last_attended: date | None
    latest_missed: date


class NoChurchReasonSchema(CamelModel):
    kind: Literal["noChurch"] = "noChurch"
    group_id: int
    sundays: int


class NewReasonSchema(CamelModel):
    kind: Literal["new"] = "new"
    group_id: int
    joined_at: date


class QuietReasonSchema(CamelModel):
    kind: Literal["quiet"] = "quiet"
    group_id: int
    # null: nothing noted ever.
    days_since_touch: int | None


ReasonSchema = Annotated[
    MissedMeetingsReasonSchema | NoChurchReasonSchema | NewReasonSchema | QuietReasonSchema,
    Field(discriminator="kind"),
]


class LastTouchSchema(CamelModel):
    date: date
    kind: Literal["observation", "careLog", "tag", "conversation", "care"]


class CheckedOnCareLogSchema(CamelModel):
    via: Literal["careLog"] = "careLog"
    entry_id: int
    date: date
    kind: CareLogKind
    by_name: str


class CheckedOnObservationSchema(CamelModel):
    via: Literal["observation"] = "observation"
    report_id: int
    date: date


CheckedOnSchema = Annotated[CheckedOnCareLogSchema | CheckedOnObservationSchema, Field(discriminator="via")]


class PersonToCheckOnSchema(CamelModel):
    person: InsightPersonSchema
    groups: list[InsightGroupSchema]
    # The first is the main reason (rule 9).
    reasons: list[ReasonSchema]
    last_touch: LastTouchSchema | None
    checked_on: CheckedOnSchema | None


class PeopleToCheckOnSchema(CamelModel):
    today: date
    # Open rows first, in rule 15's order, then the checked-on ones.
    items: list[PersonToCheckOnSchema]
    open_count: int
    checked_count: int
