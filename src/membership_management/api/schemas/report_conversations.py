from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import Discriminator, StringConstraints, Tag

from membership_management.api.schemas.base import CamelModel
from membership_management.api.schemas.care_log import CareLogPersonSchema
from membership_management.api.schemas.person import PersonSchema
from membership_management.data.care.models import CareLogKind
from membership_management.data.small_groups.models import (
    ConversationSide,
    ConversationStatus,
    GroupAudience,
    ReportSection,
)


class AttendanceAnchorSchema(CamelModel):
    """A thread about one member's attendance row."""

    type: Literal["attendance"] = "attendance"
    member_id: int


class GuestAttendanceAnchorSchema(CamelModel):
    """A thread about one guest's attendance row."""

    type: Literal["attendance"] = "attendance"
    guest_id: int


class SectionAnchorSchema(CamelModel):
    """A thread about one of the report's texts (prayer & follow-up rule 14)."""

    type: Literal["section"] = "section"
    key: ReportSection


class CareLogAnchorSchema(CamelModel):
    """A thread about a care log entry (care-sharing Part 2): the entry's own conversation."""

    type: Literal["careLog"] = "careLog"
    care_log_entry_id: int


def _anchor_kind(value: object) -> str:
    """Discriminator: `type` can't tell a member's attendance anchor from a guest's, so look at the id."""
    if isinstance(value, dict):
        kind, has_guest = value.get("type"), "guestId" in value or "guest_id" in value
    else:
        kind, has_guest = getattr(value, "type", None), hasattr(value, "guest_id")
    if kind == "section":
        return "section"
    if kind == "careLog":
        return "careLog"
    return "guest" if has_guest else "member"


# What the thread is about; clients switch on `type`, then on which id is there (`memberId`/`guestId`).
ConversationAnchorSchema = Annotated[
    Annotated[AttendanceAnchorSchema, Tag("member")]
    | Annotated[GuestAttendanceAnchorSchema, Tag("guest")]
    | Annotated[SectionAnchorSchema, Tag("section")]
    | Annotated[CareLogAnchorSchema, Tag("careLog")],
    Discriminator(_anchor_kind),
]


class ConversationSummarySchema(CamelModel):
    id: int
    anchor: ConversationAnchorSchema
    # Who it's about, a member or a guest; null for a section thread.
    person: PersonSchema | None
    status: ConversationStatus
    comment_count: int
    unread: bool
    needs_my_reply: bool
    last_comment_at: datetime


class ConversationCountsSchema(CamelModel):
    total: int
    needs_my_reply: int


class ReportConversationsSchema(CamelModel):
    conversations: list[ConversationSummarySchema]
    counts: ConversationCountsSchema


class ConversationPersonSchema(CamelModel):
    member_id: int
    name: str


class CommentAuthorSchema(CamelModel):
    member_id: int
    name: str
    side: ConversationSide


class ConversationCommentSchema(CamelModel):
    id: int
    author: CommentAuthorSchema
    # null when deleted: the stored text is never returned again.
    body: str | None
    created_at: datetime
    edited_at: datetime | None
    deleted: bool
    mine: bool


class ConversationThreadSchema(CamelModel):
    id: int
    anchor: ConversationAnchorSchema
    # Who it's about, a member or a guest; there even when the attendance row is gone. Null for a
    # section thread.
    person: PersonSchema | None
    status: ConversationStatus
    resolved_by: ConversationPersonSchema | None
    resolved_at: datetime | None
    first_unread_comment_id: int | None
    comments: list[ConversationCommentSchema]


# Rule 7: plain text, 1-4000 characters after trimming.
CommentBody = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class CommentBodySchema(CamelModel):
    body: CommentBody


class InboxGroupSchema(CamelModel):
    id: int
    name: str
    closed: bool
    audience: GroupAudience


class InboxReportSchema(CamelModel):
    id: int
    meeting_date: date


class InboxLastCommentSchema(CamelModel):
    author_name: str
    mine: bool
    deleted: bool
    # First 160 characters of the newest non-deleted comment; null when every comment is deleted.
    excerpt: str | None
    created_at: datetime


class InboxCareLogEntrySchema(CamelModel):
    """What a care thread is about (care-sharing Part 2, rule 23): the entry's kind and date, and the
    people it is about (`viewable` says whether the caller may open their page, tags rule 12)."""

    id: int
    kind: CareLogKind
    occurred_on: date
    people: list[CareLogPersonSchema]


class InboxItemSchema(CamelModel):
    id: int
    status: ConversationStatus
    needs_my_reply: bool
    unread: bool
    anchor: ConversationAnchorSchema
    # Who it's about, a member or a guest; null for a section thread.
    person: PersonSchema | None
    # `group` and `report` are null exactly when `careLogEntry` is set (a care thread has neither).
    group: InboxGroupSchema | None
    report: InboxReportSchema | None
    care_log_entry: InboxCareLogEntrySchema | None = None
    last_comment: InboxLastCommentSchema
    resolved_by: ConversationPersonSchema | None
    comment_count: int


class InboxCountsSchema(CamelModel):
    reply: int
    open: int
    resolved: int
    # Rule 17: threads unread for the caller, any status. Not in the sidebar badge.
    unread: int


class InboxSchema(CamelModel):
    items: list[InboxItemSchema]
    counts: InboxCountsSchema
    total: int


class ConversationBadgeSchema(CamelModel):
    """The sidebar's Conversations item (rule 17): the gold number, and the dot staff-app shows when
    the number is 0 and something is unread. Both over the whole inbox, no group filter."""

    needs_my_reply: int
    # Rule 17, Part 1c: any thread unread for the caller (the *Unread* tab is non-empty).
    has_unread: bool


class MarkAllReadSchema(CamelModel):
    """*Mark all read* (rule 17): how many threads were unread for the caller and no longer are."""

    marked: int


class ResolveBodySchema(CamelModel):
    """The newest comment the caller saw (null: the thread has no live comments), so a comment posted
    since can't be resolved over unseen. Required, so a client can't skip the check by omission."""

    last_comment_id: int | None
