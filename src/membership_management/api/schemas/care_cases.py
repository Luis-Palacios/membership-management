"""Cares as the API sends and takes them (care spec, Part 2). Exact shapes: `docs/CARE-API-HANDOFF.md`, *For
the other repos*, Part 2."""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import Field

from membership_management.api.schemas.base import CamelModel
from membership_management.api.schemas.care_log import (
    CareLogAuthorSchema,
    CareLogEntrySchema,
    CareLogPersonSchema,
    CareLogSourceSchema,
    CarePersonRefSchema,
)
from membership_management.data.care.models import CareStatus, CareVisibility
from membership_management.data.small_groups.models import ReportSection

CheckInValue = Literal["overdue", "due", "later", "none"]


class CareWhoSchema(CamelModel):
    """Who did something. Both null for someone with no linked member (an event written by an account
    that has none)."""

    member_id: int | None
    name: str | None


class CareOwnerSchema(CamelModel):
    member_id: int
    name: str
    added_at: datetime


class CarePrayerSummarySchema(CamelModel):
    text: str
    shared_by: CareLogAuthorSchema | None
    shared_at: datetime


class CareLinkSchema(CamelModel):
    """What the care was started from or linked to (rules 34 to 36). The ids of what to open are null when
    the caller can't open the source (`source.visible` false) or it is gone."""

    id: int
    kind: Literal["attendance", "section", "conversation"]
    source: CareLogSourceSchema
    member_id: int | None
    guest_id: int | None
    conversation_id: int | None
    created_at: datetime


class CareStreamEntrySchema(CamelModel):
    type: Literal["entry"] = "entry"
    at: datetime
    entry: CareLogEntrySchema


class CareStreamDeletedSchema(CamelModel):
    """ "Entry deleted · date" (rule 10): what is left of a deleted entry inside the care."""

    type: Literal["entryDeleted"] = "entryDeleted"
    at: datetime
    entry_id: int
    occurred_on: date


class CareStreamEventSchema(CamelModel):
    type: Literal["event"] = "event"
    id: int
    at: datetime
    kind: str
    data: dict[str, Any]
    by: CareWhoSchema


CareStreamItemSchema = Annotated[
    CareStreamEntrySchema | CareStreamDeletedSchema | CareStreamEventSchema, Field(discriminator="type")
]


class CareCheckInSuggestionSchema(CamelModel):
    urgent: int
    open: int
    monitoring: int


class CareCaseDetailSchema(CamelModel):
    id: int
    title: str
    description: str
    others: str | None
    status: CareStatus
    urgent: bool
    visibility: CareVisibility
    # Null once closed.
    next_check_in_on: date | None
    check_in: CheckInValue
    people: list[CareLogPersonSchema]
    owners: list[CareOwnerSchema]
    needs_owner: bool
    prayer_summary: CarePrayerSummarySchema | None
    started_by: CareLogAuthorSchema
    created_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None
    closing_note: str | None
    links: list[CareLinkSchema]
    # Newest first.
    stream: list[CareStreamItemSchema]
    unread: bool
    last_read_at: datetime | None
    # False only in the response to a write that took the caller's own access away; then the next GET is 404.
    can_open: bool
    can_manage: bool
    can_update: bool
    can_take: bool
    check_in_suggestion_days: CareCheckInSuggestionSchema


class CareOwnerChangeSchema(CareCaseDetailSchema):
    """`POST …/owners`: the detail, and whether being an owner is what gives them access (rule 27)."""

    grants_access: bool


class CareSourceInputSchema(CamelModel):
    """What the care starts from or links to (rules 34, 35): an attendance row, a report section, a
    conversation thread (as `POST /care-log`'s source) or a care log entry, which moves inside."""

    kind: Literal["attendance", "section", "conversation", "careLogEntry"]
    report_id: int | None = None
    member_id: int | None = None
    guest_id: int | None = None
    section: ReportSection | None = None
    conversation_id: int | None = None
    entry_id: int | None = None


class CareCaseStartSchema(CamelModel):
    """`visibility` and the check-in are checked by the service so a miss is a 422 with a `code`."""

    title: str
    description: str
    people: list[CarePersonRefSchema] = Field(default_factory=list)
    others: str | None = None
    visibility: CareVisibility | None = None
    owners: list[int] = Field(default_factory=list)
    urgent: bool = False
    next_check_in_on: date | None = None
    prayer_summary: str | None = None
    source: CareSourceInputSchema | None = None


class CareCaseUpdateSchema(CamelModel):
    """Only what is sent changes. No status and no check-in (rule 23)."""

    title: str | None = None
    description: str | None = None
    others: str | None = None
    people: list[CarePersonRefSchema] | None = None
    visibility: CareVisibility | None = None
    urgent: bool | None = None
    prayer_summary: str | None = None


class CareStatusBodySchema(CamelModel):
    status: CareStatus
    next_check_in_on: date | None = None
    closing_note: str | None = None


class CareOwnerBodySchema(CamelModel):
    member_id: int


class CareLinkBodySchema(CamelModel):
    source: CareSourceInputSchema


class CareRefSchema(CamelModel):
    """A care as another page mentions it (only for cares the caller can open)."""

    id: int
    title: str


class CareLinkedRefSchema(CareRefSchema):
    """The care as the linked lookup names it: id, title and status."""

    status: CareStatus


class CareLinkedAttendanceSchema(CamelModel):
    type: Literal["attendance"] = "attendance"
    member_id: int | None
    guest_id: int | None


class CareLinkedSectionSchema(CamelModel):
    type: Literal["section"] = "section"
    section: ReportSection


class CareLinkedConversationSchema(CamelModel):
    type: Literal["conversation"] = "conversation"
    conversation_id: int


class CareLinkedSchema(CamelModel):
    """A care linked to a row, section or thread of a report (rule 37), for the cares the caller can open."""

    report_id: int
    anchor: Annotated[
        CareLinkedAttendanceSchema | CareLinkedSectionSchema | CareLinkedConversationSchema,
        Field(discriminator="type"),
    ]
    care_case: CareLinkedRefSchema


class CareRowPersonSchema(CamelModel):
    member_id: int | None
    guest_id: int | None
    name: str


class CareRowGroupSchema(CamelModel):
    id: int
    name: str


class CareLastUpdateSchema(CamelModel):
    """The newest thing in the care for the caller: an entry they see (`text`) or an event (`eventKind`)."""

    at: datetime
    by: CareWhoSchema | None
    text: str | None
    event_kind: str | None


class CareCaseRowSchema(CamelModel):
    id: int
    title: str
    status: CareStatus
    urgent: bool
    visibility: CareVisibility
    people: list[CareRowPersonSchema]
    groups: list[CareRowGroupSchema]
    owners: list[CareWhoSchema]
    needs_owner: bool
    next_check_in_on: date | None
    check_in: CheckInValue
    last_update: CareLastUpdateSchema | None
    unread: bool
    last_activity_at: datetime
    # When it was closed; a closed care still takes updates (rule 31), so `last_activity_at` moves past it.
    closed_at: datetime | None


class CareCaseListSchema(CamelModel):
    items: list[CareCaseRowSchema]
    total: int
    page: int
    page_size: int


class CareCountsSchema(CamelModel):
    attention: int
    open: int
    unread: int
    prayer: int
    closed: int
    # The sidebar's number: the caller's own cares overdue or due, and with `care: all` those with no owner.
    badge: int


class CarePrayerRowSchema(CamelModel):
    text: str
    shared_by: CareWhoSchema | None
    shared_at: datetime
    # Null when the caller can't open the care: the summary alone is shared (rule 32).
    care_case: CareRefSchema | None


class CareMovePreviewSchema(CamelModel):
    """What moving an entry under a care would do to who sees it (rule 34). `participants` keep the entry
    whatever `change` says; its author always does."""

    entry_id: int
    before: Literal["leaders", "private"]
    after: CareVisibility
    change: Literal["narrows", "widens", "same"]
    participants: list[CareWhoSchema]
    author_keeps_access: bool = True
