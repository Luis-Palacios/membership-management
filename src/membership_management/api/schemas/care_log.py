from datetime import date, datetime, time
from typing import Annotated, Literal

from pydantic import Field, PlainSerializer, StringConstraints

from membership_management.api.schemas.base import CamelModel
from membership_management.api.schemas.person import PersonSchema
from membership_management.api.schemas.small_group_reports import TagSearchGroupSchema
from membership_management.data.care.models import (
    CareLogKind,
    CareLogSourceKind,
    CareLogStatus,
    CareLogVisibility,
    CareStatus,
)
from membership_management.data.small_groups.models import ConversationStatus, ReportSection

# "12:30", not "12:30:00": the API sends and takes hours and minutes.
ClockTime = Annotated[time, PlainSerializer(lambda value: value.strftime("%H:%M"), return_type=str)]
MeetingModeValue = Literal["inPerson", "online"]
# Care-sharing rule 22: the message to the elders. Trimmed; nothing left means no message.
ShareMessage = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class CarePersonRefSchema(CamelModel):
    """Someone an entry is about: exactly one of the two ids (checked with a `people` code)."""

    member_id: int | None = None
    guest_id: int | None = None


class CareLogSourceInputSchema(CamelModel):
    """What the entry is logged from (rule 12): an attendance row (`reportId` and one of `memberId`,
    `guestId`), a report section (`reportId` and `section`) or a conversation thread (`conversationId`)."""

    kind: CareLogSourceKind
    report_id: int | None = None
    member_id: int | None = None
    guest_id: int | None = None
    section: ReportSection | None = None
    conversation_id: int | None = None


# The length limits are checked by the service, so a too-long text is a 422 with a `code`.
class CareLogCreateSchema(CamelModel):
    kind: CareLogKind
    status: CareLogStatus = CareLogStatus.DONE
    meeting_mode: MeetingModeValue | None = None
    occurred_on: date
    occurred_at_time: ClockTime | None = None
    people: list[CarePersonRefSchema]
    others: str | None = None
    participants: list[int] = Field(default_factory=list)
    heard_from: str | None = None
    text: str | None = None
    # Outside a care it defaults to `leaders`; inside one (`careCaseId`) sending it is a 422 `visibility`.
    visibility: CareLogVisibility | None = None
    source: CareLogSourceInputSchema | None = None
    # Part 2: write the entry inside this care (the caller opens it and holds `care: update`), and, for a
    # manager, move the care's next check-in with it.
    care_case_id: int | None = None
    next_check_in_on: date | None = None
    share_with_elders: bool = False
    # Rule 22: the first comment of the shared entry's conversation. Only with `shareWithElders` (else
    # 422 `share_message`); inside a care it is a 409 `inside_care`, as there is no thread there.
    share_message: ShareMessage | None = None


class CareLogUpdateSchema(CamelModel):
    """Every field of the create body, all optional: only what is sent changes. The status isn't edited
    (complete or cancel a plan instead) and the source never changes."""

    kind: CareLogKind | None = None
    status: CareLogStatus | None = None
    meeting_mode: MeetingModeValue | None = None
    occurred_on: date | None = None
    occurred_at_time: ClockTime | None = None
    people: list[CarePersonRefSchema] | None = None
    others: str | None = None
    participants: list[int] | None = None
    heard_from: str | None = None
    text: str | None = None
    visibility: CareLogVisibility | None = None
    source: CareLogSourceInputSchema | None = None


class CareLogCompleteSchema(CamelModel):
    text: str | None = None
    occurred_on: date | None = None
    share_with_elders: bool = False
    # Rule 22, as on create: only with `shareWithElders` (else 422 `share_message`).
    share_message: ShareMessage | None = None


class CareLogCancelSchema(CamelModel):
    reason: str | None = None


class CareLogPersonSchema(CamelModel):
    # Exactly one of the two ids.
    member_id: int | None
    guest_id: int | None
    name: str
    # Whether the caller may open this person's page (report tags rule 12).
    viewable: bool


class CareLogParticipantSchema(CamelModel):
    member_id: int
    name: str


class CareLogAuthorSchema(CamelModel):
    member_id: int
    name: str


class CareLogSourceGroupSchema(CamelModel):
    id: int
    name: str


class CareLogSourceSchema(CamelModel):
    kind: CareLogSourceKind
    # Null when the caller can't open the source or it is gone.
    report_id: int | None
    meeting_date: date | None
    small_group: CareLogSourceGroupSchema | None
    # False when the caller can't open it ("A report note you don't have access to").
    visible: bool
    # Section sources only: `prayer`, `praise` or `followUp`.
    section: ReportSection | None = None
    # True when the report or thread was deleted.
    gone: bool


class CareLogNoteSchema(CamelModel):
    """One person's note on an entry they took part in (Part 1c). Revisions are never returned."""

    id: int
    # Who wrote it: kept when they leave *With* (rule 61).
    author: CareLogAuthorSchema
    text: str
    created_at: datetime
    edited_at: datetime | None
    # Only the writer edits or deletes it (the entry's author included, rule 61).
    can_edit: bool


class CareLogNoteBodySchema(CamelModel):
    """Create or edit a note: 1-4000 characters after trimming, checked by the service (422 `text`)."""

    text: str


class CareLogCareSchema(CamelModel):
    """The care an entry sits in, shown only to someone who can open that care (Part 2 decisions 3)."""

    id: int
    title: str
    status: CareStatus


class CareLogShareRecipientSchema(CamelModel):
    """One elder/admin who received the share (care-sharing spec, rules 9-12)."""

    member_id: int
    name: str
    seen_at: datetime | None


class CareLogShareSchema(CamelModel):
    """Who shared an entry with the elders and who has seen it (care-sharing spec, rule 12).
    `recipients` is null for anyone except the sharer and the recipients."""

    shared_by: CareLogAuthorSchema
    shared_at: datetime
    recipients_pending: bool
    recipients: list[CareLogShareRecipientSchema] | None


class CareLogShareBodySchema(CamelModel):
    """`POST /care-log/{id}/share` (care-sharing rule 22): an optional message to the elders, which becomes
    the conversation's first comment. Trimmed; nothing left means no message."""

    message: ShareMessage | None = None


class CareLogConversationSchema(CamelModel):
    """The entry's thread as the caller sees it (care-sharing rules 16-21): row indicators only; the
    comments are `GET /care-log/{id}/conversation`."""

    id: int
    status: ConversationStatus
    comment_count: int
    unread: bool
    needs_my_reply: bool


class CareLogEntrySchema(CamelModel):
    id: int
    kind: CareLogKind
    status: CareLogStatus
    meeting_mode: MeetingModeValue | None
    occurred_on: date
    occurred_at_time: ClockTime | None
    people: list[CareLogPersonSchema]
    others: str | None
    participants: list[CareLogParticipantSchema]
    heard_from: str | None
    # Null only for a plan with no purpose.
    text: str | None
    # Null inside a care: the care's audience decides (rule 9).
    visibility: CareLogVisibility | None
    # Only on a cancelled entry.
    cancel_reason: str | None
    author: CareLogAuthorSchema
    source: CareLogSourceSchema | None
    # Planned, and its moment has passed in church time (`plan_past_due`): *Record how it went*.
    past_due: bool
    # The author edits and deletes; the author or a participant completes or cancels a plan.
    can_edit: bool
    can_complete: bool
    # Notes from those who took part (rules 59-63), oldest first; seen by whoever sees the entry.
    notes: list[CareLogNoteSchema]
    # Done, with participants, the caller is its author or one of them, has no note yet and may write.
    can_add_note: bool
    edited_at: datetime | None
    created_at: datetime
    # Null outside a care, and inside one the caller can't open (a participant sees the entry alone).
    care_case: CareLogCareSchema | None = None
    # Care sharing (care-sharing spec, Part 1): null until shared.
    share: CareLogShareSchema | None = None
    # True when sharing is enabled, the entry is done, not yet shared, and caller is author or participant
    # with `careLog: create` and a linked member.
    can_share: bool = False
    # Care-sharing Part 2: the entry's thread, null until someone comments (and for a caller without
    # `careLog: view`, who can't open it).
    conversation: CareLogConversationSchema | None = None
    # Done, outside a care, and the caller has `careLog: create` and a linked member.
    can_comment: bool = False


class CareLogCreatedSchema(CareLogEntrySchema):
    """`POST /care-log`: the entry, plus what a check-in sent with it did to its care (both null / false
    outside a care or without `nextCheckInOn`)."""

    next_check_in_on: date | None = None
    check_in_moved: bool = False


class CareAudienceBodySchema(CamelModel):
    """An entry not saved yet: who it is about, who may see it, and who is "with" (counts are checked with
    a `people` / `participants` code). With `careCaseId` the care's audience decides and `visibility` is
    ignored."""

    people: list[CarePersonRefSchema] = Field(default_factory=list)
    visibility: CareLogVisibility = CareLogVisibility.LEADERS
    participants: list[int]
    care_case_id: int | None = None


class CareAudienceGainSchema(CamelModel):
    member_id: int
    name: str


class CareAudienceSchema(CamelModel):
    # The participants who would see the entry only because they are named (rule 3), in the order sent.
    # Null: not known (auth-server couldn't be asked), so show no warning.
    gains: list[CareAudienceGainSchema] | None


class CareLogComingUpSchema(CamelModel):
    """The caller's own plans (care spec rule 11); no paging, the lists stay short."""

    # Planned and past due (`plan_past_due`: its time passed, or its day is over), oldest first.
    past_due: list[CareLogEntrySchema]
    # The rest, through the next 7 days, soonest first.
    upcoming: list[CareLogEntrySchema]


class ReportCareDraftFieldsSchema(CamelModel):
    """A queued entry's fields: `POST /care-log`'s body without `source` (care spec rule 65). Checked the
    same way, with the same 422 codes."""

    kind: CareLogKind
    status: CareLogStatus = CareLogStatus.DONE
    meeting_mode: MeetingModeValue | None = None
    occurred_on: date
    occurred_at_time: ClockTime | None = None
    people: list[CarePersonRefSchema]
    others: str | None = None
    participants: list[int] = Field(default_factory=list)
    heard_from: str | None = None
    text: str | None = None
    visibility: CareLogVisibility = CareLogVisibility.LEADERS
    # Only here to be refused (422 `care_case`): a queued entry never goes inside a care.
    care_case_id: int | None = None
    share_with_elders: bool = False
    # Rule 22: sent as the first comment when the report is submitted. Only with `shareWithElders`
    # (else 422 `share_message`).
    share_message: ShareMessage | None = None


class ReportCareDraftCreateSchema(ReportCareDraftFieldsSchema):
    """The fields plus the attendance row it is queued from: exactly one of `memberId` and `guestId`."""

    row: CarePersonRefSchema


class ReportCareDraftSchema(CamelModel):
    """An entry queued from a draft report's attendance row. Only its writer ever receives it."""

    id: int
    # `{ "memberId": 31 }` or `{ "guestId": 4 }`.
    row: dict[str, int]
    kind: CareLogKind
    status: CareLogStatus
    meeting_mode: MeetingModeValue | None
    occurred_on: date
    occurred_at_time: ClockTime | None
    text: str | None
    heard_from: str | None
    others: str | None
    visibility: CareLogVisibility
    people: list[CareLogPersonSchema]
    participants: list[CareLogParticipantSchema]
    share_with_elders: bool
    share_message: str | None
    created_at: datetime
    updated_at: datetime


class CarePersonSearchRowSchema(CamelModel):
    """Only what tells people apart, like the tag search: no email, address, notes or attendance."""

    person: PersonSchema
    groups: list[TagSearchGroupSchema]
    # Guests only; null for members and for guests without 4 phone digits.
    phone_last4: str | None
