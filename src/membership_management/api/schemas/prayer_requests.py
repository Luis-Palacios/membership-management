from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, model_validator

from membership_management.api.schemas.base import CamelModel
from membership_management.api.schemas.small_group_reports import SegmentInputSchema, SegmentSchema
from membership_management.data.prayer.models import (
    PrayerAnswerKind,
    PrayerStatus,
    PrayerUpdateKind,
    PrayerVisibility,
)

Segments = Annotated[list[SegmentInputSchema], Field(max_length=200)]


class PrayerRequestCreateSchema(CamelModel):
    """`POST /prayer-requests`: a request with no report (rule 3)."""

    # Null is the church.
    small_group_id: int | None = None
    requested_on: date
    segments: Segments
    others: Annotated[str | None, StringConstraints(max_length=1000)] = None
    visibility: PrayerVisibility


class PrayerRequestPatchSchema(CamelModel):
    """`PATCH /prayer-requests/{id}`: only what is sent changes. `segments` is refused (409 `report`) while
    the request is linked to a report."""

    segments: Segments | None = None
    others: Annotated[str | None, StringConstraints(max_length=1000)] = None
    visibility: PrayerVisibility | None = None
    requested_on: date | None = None

    @model_validator(mode="after")
    def not_null_when_sent(self) -> "PrayerRequestPatchSchema":
        for name in ("segments", "visibility", "requested_on"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be null.")
        return self


class PrayerStatusBodySchema(CamelModel):
    """`POST /prayer-requests/{id}/status`: `answered` needs `answerKind`, `answer` and (optionally)
    `answeredOn`; `closed` and `praying` take an optional `note`."""

    status: PrayerStatus
    answer_kind: PrayerAnswerKind | None = None
    answer: Annotated[str | None, StringConstraints(max_length=10000)] = None
    answered_on: date | None = None
    note: Annotated[str | None, StringConstraints(max_length=10000)] = None


class PrayerPrayedBodySchema(CamelModel):
    report_id: int


class PrayerUpdateBodySchema(CamelModel):
    text: Annotated[str, StringConstraints(max_length=10000)]


class PrayerGroupSchema(CamelModel):
    id: int
    name: str


class PrayerAuthorSchema(CamelModel):
    member_id: int
    name: str


class PrayerSourceSchema(CamelModel):
    report_id: int
    meeting_date: date


class PrayerLastUpdateSchema(CamelModel):
    """The newest note on a request (the report form's list and the rows show it)."""

    text: str
    created_at: datetime
    author: PrayerAuthorSchema | None


class PrayerRequestRowSchema(CamelModel):
    id: int
    # Null for the church.
    small_group: PrayerGroupSchema | None
    requested_on: date
    segments: list[SegmentSchema]
    others: str | None
    visibility: PrayerVisibility
    status: PrayerStatus
    answer_kind: PrayerAnswerKind | None
    answer: str | None
    answered_on: date | None
    closed_note: str | None
    last_activity_at: datetime
    needs_update: bool
    last_update: PrayerLastUpdateSchema | None
    # The report it came from; null with no report, and when the viewer can't open it.
    source: PrayerSourceSchema | None
    unlinked_from_report: bool
    author: PrayerAuthorSchema
    can_change: bool
    can_delete: bool


class PrayerStreamItemSchema(CamelModel):
    id: int
    kind: PrayerUpdateKind
    text: str | None
    data: dict[str, Any]
    author: PrayerAuthorSchema | None
    created_at: datetime
    edited_at: datetime | None
    can_edit: bool


class PrayerRequestDetailSchema(PrayerRequestRowSchema):
    stream: list[PrayerStreamItemSchema]
    # True when the request came from a report the viewer can edit: *Edit in the report* (rule 8).
    edit_in_report: bool


class PrayerRequestListSchema(CamelModel):
    items: list[PrayerRequestRowSchema]
    next_cursor: str | None


class PrayerCountsSchema(CamelModel):
    praying: int
    answered: int
    needs_update: int
    all: int


class PrayerRequestRefSchema(CamelModel):
    """What a report item says about its request (rule 21), only for viewers who can see it."""

    id: int
    status: PrayerStatus
    answer_kind: PrayerAnswerKind | None


class PrayerOpenRowSchema(PrayerRequestRowSchema):
    # *Still praying* is already recorded for the report the form is on (pressing it again does nothing).
    prayed_on_this_report: bool


class PrayerOpenListSchema(CamelModel):
    """The report form's *Still praying for* list (rule 16): the group's `praying` requests the caller can
    see, newest first, without the ones this report created."""

    items: list[PrayerOpenRowSchema]


PrayerTab = Literal["praying", "answered", "needsUpdate", "all"]
