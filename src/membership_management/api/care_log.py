"""Care log entries as the API sends them: the response schema, shared by the care log routes and the
person timeline."""

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from membership_management.api.access import comment_side, viewable_people
from membership_management.api.care_access import CareContext
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.jwt_auth import has_permission
from membership_management.api.schemas.care_log import (
    CareLogAuthorSchema,
    CareLogCareSchema,
    CareLogConversationSchema,
    CareLogEntrySchema,
    CareLogNoteSchema,
    CareLogParticipantSchema,
    CareLogPersonSchema,
    CareLogShareRecipientSchema,
    CareLogShareSchema,
    CareLogSourceGroupSchema,
    CareLogSourceInputSchema,
    CareLogSourceSchema,
    MeetingModeValue,
)
from membership_management.data.care.conversation_services import summaries_for_entries
from membership_management.data.care.models import (
    CareCase,
    CareLogEntry,
    CareLogEntryPerson,
    CareLogEntryShare,
    CareLogSourceKind,
    CareLogStatus,
    MeetingMode,
)
from membership_management.data.care.queries import care_visible_condition
from membership_management.data.care.results import SourceInput, SourceRef
from membership_management.data.care.services import (
    CareLogInvalidError,
    can_add_note,
    is_participant,
    notes_for_entries,
    plan_past_due,
    shares_for_entries,
    source_refs,
)
from membership_management.data.care.share_notifications import SHARE_DEADLINE
from membership_management.data.small_groups.models import ReportStatus
from membership_management.data.small_groups.results import PersonKey, person_key
from membership_management.notifications.config import notification_settings

_MODE_TO_API: dict[MeetingMode, MeetingModeValue] = {
    MeetingMode.IN_PERSON: "inPerson",
    MeetingMode.ONLINE: "online",
}
_MODE_FROM_API: dict[str, MeetingMode] = {value: mode for mode, value in _MODE_TO_API.items()}


def meeting_mode_from_api(value: str | None) -> MeetingMode | None:
    return _MODE_FROM_API[value] if value is not None else None


def source_input(source: CareLogSourceInputSchema) -> SourceInput:
    """The source the caller named, checked for shape (422 `source`); whether it exists and may be seen is
    for `resolve_source` and `source_visible`."""
    if source.kind == CareLogSourceKind.ATTENDANCE:
        if source.report_id is None or (source.member_id is None) == (source.guest_id is None):
            raise CareLogInvalidError("source", "An attendance source needs a report and one person.")
        person: PersonKey = (
            ("member", source.member_id) if source.member_id is not None else ("guest", source.guest_id or 0)
        )
        return SourceInput(CareLogSourceKind.ATTENDANCE, report_id=source.report_id, person=person)
    if source.kind == CareLogSourceKind.SECTION:
        if source.report_id is None or source.section is None:
            raise CareLogInvalidError("source", "A section source needs a report and a section.")
        return SourceInput(CareLogSourceKind.SECTION, report_id=source.report_id, section=source.section)
    if source.conversation_id is None:
        raise CareLogInvalidError("source", "A conversation source needs a conversation.")
    return SourceInput(CareLogSourceKind.CONVERSATION, conversation_id=source.conversation_id)


def source_visible(ref: SourceRef, ctx: CareContext) -> bool:
    """Whether the caller may open what an entry was logged from (rule 12). A report that is still a draft
    is never offered. Attendance rows, follow-up and threads follow the observation audience (reports
    rule 9); prayer and praise sections only need the report's group in the caller's scope."""
    if not ref.exists or ref.group_id is None or ref.report_status != ReportStatus.SUBMITTED:
        return False
    if ref.needs_observation_audience:
        return ctx.observation_groups is None or ref.group_id in ctx.observation_groups
    return ctx.group_scope is not None and ctx.group_scope.includes(ref.group_id)


def source_schema(ref: SourceRef, ctx: CareContext) -> CareLogSourceSchema:
    if not ref.exists:
        return CareLogSourceSchema(
            kind=ref.kind,
            report_id=None,
            meeting_date=None,
            small_group=None,
            visible=False,
            section=None,
            gone=True,
        )
    if not source_visible(ref, ctx) or ref.group_id is None or ref.group_name is None:
        return CareLogSourceSchema(
            kind=ref.kind,
            report_id=None,
            meeting_date=None,
            small_group=None,
            visible=False,
            section=None,
            gone=False,
        )
    return CareLogSourceSchema(
        kind=ref.kind,
        section=ref.section,
        report_id=ref.report_id,
        meeting_date=ref.meeting_date,
        small_group=CareLogSourceGroupSchema(id=ref.group_id, name=ref.group_name),
        visible=True,
        gone=False,
    )


def _person_name(person: CareLogEntryPerson) -> str:
    owner = person.member if person.member is not None else person.guest
    return owner.name if owner is not None else ""


def ensure_sharing_enabled() -> None:
    """Rule 8: share endpoints and `shareWithElders` answer 404 `sharing_disabled` while the flag is off."""
    if not notification_settings.care_log_share_notifications_enabled:
        raise CodedHTTPError(404, "Care log sharing is turned off.", "sharing_disabled")


def share_schema(share: CareLogEntryShare, *, caller_user_id: str) -> CareLogShareSchema:
    """Rule 12: `recipients` is null for anyone except the sharer and the recipients, and ordered seen
    first (by `seenAt` asc) then by name."""
    can_see_recipients = share.shared_by_user_id == caller_user_id or any(
        r.user_id == caller_user_id for r in share.recipients
    )
    recipients: list[CareLogShareRecipientSchema] | None = None
    if can_see_recipients:
        epoch = datetime.min.replace(tzinfo=UTC)
        sorted_recipients = sorted(
            share.recipients,
            key=lambda r: (r.seen_at is None, r.seen_at or epoch, r.member.name.lower()),
        )
        recipients = [
            CareLogShareRecipientSchema(member_id=r.member_id, name=r.member.name, seen_at=r.seen_at)
            for r in sorted_recipients
        ]
    return CareLogShareSchema(
        shared_by=CareLogAuthorSchema(member_id=share.shared_by_member_id, name=share.shared_by.name),
        shared_at=share.created_at,
        recipients_pending=(
            share.recipients_resolved_at is None and share.created_at + SHARE_DEADLINE > datetime.now(UTC)
        ),
        recipients=recipients,
    )


def entry_schemas(
    db: Session, ctx: CareContext, entries: Sequence[CareLogEntry], *, now: datetime
) -> list[CareLogEntrySchema]:
    """The entries as the caller sees them: names, which people link (tags rule 12), the source's state
    for this caller. Everyone on the response is looked up once, not per entry."""
    people: set[PersonKey] = {person_key(p.member_id, p.guest_id) for entry in entries for p in entry.people}
    viewable = viewable_people(db, ctx.claims, people, ctx.member_scope, ctx.guest_scope)
    refs = source_refs(db, entries)
    can_write = has_permission(ctx.claims, "careLog", "create")
    # Only done entries take notes (rule 59): *Coming up* (all plans) asks for none.
    done_ids = [entry.id for entry in entries if entry.status == CareLogStatus.DONE]
    notes = notes_for_entries(db, done_ids)
    shares = shares_for_entries(db, done_ids)
    # Care-sharing Part 2: the thread's row indicators, for those who may open it (`careLog: view`).
    can_open_threads = has_permission(ctx.claims, "careLog", "view")
    conversations = (
        summaries_for_entries(db, done_ids, ctx.claims.sub, comment_side(ctx.claims))
        if can_open_threads
        else {}
    )
    sharing_enabled = notification_settings.care_log_share_notifications_enabled
    member_id = ctx.member.id if ctx.member is not None else None
    # One query: the cares among these entries that the caller can open (rule 18).
    care_ids = {entry.care_case_id for entry in entries if entry.care_case_id is not None}
    cares = (
        {
            row.id: CareLogCareSchema(id=row.id, title=row.title, status=row.status)
            for row in db.execute(
                select(CareCase.id, CareCase.title, CareCase.status).where(
                    CareCase.id.in_(care_ids), care_visible_condition(ctx.viewer)
                )
            )
        }
        if care_ids
        else {}
    )
    schemas: list[CareLogEntrySchema] = []
    for entry in entries:
        mine = entry.author_user_id == ctx.claims.sub
        ref = refs.get(entry.id)
        entry_notes = notes.get(entry.id, [])
        share_row = shares.get(entry.id)
        conversation = conversations.get(entry.id)
        schemas.append(
            CareLogEntrySchema(
                id=entry.id,
                kind=entry.kind,
                status=entry.status,
                meeting_mode=_MODE_TO_API[entry.meeting_mode] if entry.meeting_mode is not None else None,
                occurred_on=entry.occurred_on,
                occurred_at_time=entry.occurred_at_time,
                people=[
                    CareLogPersonSchema(
                        member_id=p.member_id,
                        guest_id=p.guest_id,
                        name=_person_name(p),
                        viewable=person_key(p.member_id, p.guest_id) in viewable,
                    )
                    for p in entry.people
                ],
                others=entry.others,
                participants=[
                    CareLogParticipantSchema(member_id=p.member_id, name=p.member.name)
                    for p in entry.participants
                ],
                heard_from=entry.heard_from,
                text=entry.text,
                visibility=entry.visibility,
                cancel_reason=entry.cancel_reason,
                author=CareLogAuthorSchema(member_id=entry.author_member_id, name=entry.author.name),
                source=source_schema(ref, ctx) if ref is not None else None,
                past_due=entry.status == CareLogStatus.PLANNED
                and plan_past_due(entry.occurred_on, entry.occurred_at_time, now),
                can_edit=can_write and mine,
                can_complete=can_write
                and entry.status == CareLogStatus.PLANNED
                and (mine or is_participant(entry, member_id)),
                notes=[
                    CareLogNoteSchema(
                        id=note.id,
                        author=CareLogAuthorSchema(member_id=note.author_member_id, name=note.author.name),
                        text=note.text,
                        created_at=note.created_at,
                        edited_at=note.edited_at,
                        can_edit=can_write and note.author_user_id == ctx.claims.sub,
                    )
                    for note in entry_notes
                ],
                can_add_note=can_add_note(
                    entry, entry_notes, user_id=ctx.claims.sub, member_id=member_id, can_write=can_write
                ),
                edited_at=entry.edited_at,
                created_at=entry.created_at,
                care_case=cares.get(entry.care_case_id) if entry.care_case_id is not None else None,
                share=share_schema(share_row, caller_user_id=ctx.claims.sub)
                if share_row is not None
                else None,
                can_share=(
                    sharing_enabled
                    and entry.status == CareLogStatus.DONE
                    and share_row is None
                    and can_write
                    and member_id is not None
                    and (mine or is_participant(entry, member_id))
                ),
                conversation=CareLogConversationSchema(
                    id=conversation.id,
                    status=conversation.status,
                    comment_count=conversation.comment_count,
                    unread=conversation.unread,
                    needs_my_reply=conversation.needs_my_reply,
                )
                if conversation is not None
                else None,
                can_comment=(
                    can_write
                    and can_open_threads
                    and entry.status == CareLogStatus.DONE
                    and entry.care_case_id is None
                    and member_id is not None
                ),
            )
        )
    return schemas
