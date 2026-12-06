"""Care log entries queued from a draft report's attendance rows (care spec rules 65-68).

A queued entry is a `ReportCareDraft`: its writer's, and nobody else's. Submitting the report turns every
queued entry into a real care log entry in the same transaction (`create_queued_entries`, passed to
`submit_report` as its hook, since the small groups services can't import this package).
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.care.models import (
    CareLogEntry,
    CareLogKind,
    CareLogSourceKind,
    CareLogStatus,
    CareLogVisibility,
    MeetingMode,
    ReportCareDraft,
)
from membership_management.data.care.results import CareLogFields, SourceInput
from membership_management.data.care.services import (
    CareLogInvalidError,
    PersonNotFoundError,
    add_share_with_message,
    build_entry,
    check_participants,
    check_people,
    validate_fields,
)
from membership_management.data.guests.models import Guest
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import ReportStatus, SmallGroupReport
from membership_management.data.small_groups.results import DraftViewer, PersonKey, person_key
from membership_management.data.small_groups.services import (
    ReportGoneError,
    can_see_draft,
    get_led_small_group_ids,
)
from membership_management.notifications.config import notification_settings

# Rule 66: how many entries one writer may queue on one report.
MAX_QUEUED_PER_WRITER = 20

_MODE_TO_API = {MeetingMode.IN_PERSON: "inPerson", MeetingMode.ONLINE: "online"}
_MODE_FROM_API = {value: mode for mode, value in _MODE_TO_API.items()}


class ReportSubmittedError(Exception):
    """The report is no longer a draft: its queue is gone and takes no writes (409 `submitted`)."""


class DraftGoneError(Exception):
    """The writer's queued entry isn't there (deleted meanwhile): a 404."""


class RowNotOnReportError(Exception):
    """The row the entry was queued from isn't on the report's attendance list (422 `row`)."""


class TooManyQueuedError(Exception):
    """The writer already has `MAX_QUEUED_PER_WRITER` queued entries on this report (422 `too_many`)."""


class SharingDisabledAtSubmitError(Exception):
    """A queued entry asks to share with the elders while sharing is turned off (422 `sharing_disabled`)."""


class QueuedEntryFailure(Exception):  # noqa: N818  (reads as the 422 it becomes)
    """One queued entry that can't become an entry at submit: nothing is submitted (422 `care_draft`).

    `reason` is the inner code: a `CareLogInvalidError` code, `people` (gone or out of scope), `link` (the
    writer's account no longer belongs to their member), `not_visible` (the writer can no longer see the
    draft). `droppable`: the writer can no longer fix it themselves
    (`link`, `not_visible`, `people` for a person out of their reach), so the submitter may submit without
    it."""

    def __init__(
        self,
        *,
        draft_id: int,
        writer_member_id: int,
        writer_name: str,
        person: PersonKey,
        person_name: str,
        reason: str,
        detail: str,
        droppable: bool = False,
    ) -> None:
        super().__init__(detail)
        self.droppable = droppable
        self.draft_id = draft_id
        self.writer_member_id = writer_member_id
        self.writer_name = writer_name
        self.person = person
        self.person_name = person_name
        self.reason = reason
        self.detail = detail


def payload_of(fields: CareLogFields) -> dict[str, Any]:
    """What a queued entry stores: the fields as `POST /care-log` takes them (camelCase, no source)."""
    return {
        "kind": fields.kind.value,
        "status": fields.status.value,
        "meetingMode": _MODE_TO_API[fields.meeting_mode] if fields.meeting_mode is not None else None,
        "occurredOn": fields.occurred_on.isoformat(),
        "occurredAtTime": fields.occurred_at_time.strftime("%H:%M")
        if fields.occurred_at_time is not None
        else None,
        "people": [
            {"memberId": i, "guestId": None} if kind == "member" else {"memberId": None, "guestId": i}
            for kind, i in fields.people
        ],
        "others": fields.others,
        "participants": list(fields.participants),
        "heardFrom": fields.heard_from,
        "text": fields.text,
        # A queued entry is never inside a care (Part 2 decisions 5), so it has a visibility.
        "visibility": (fields.visibility or CareLogVisibility.LEADERS).value,
    }


def fields_of_payload(payload: Mapping[str, Any]) -> CareLogFields:
    mode = payload.get("meetingMode")
    at = payload.get("occurredAtTime")
    return CareLogFields(
        kind=CareLogKind(payload["kind"]),
        status=CareLogStatus(payload["status"]),
        meeting_mode=_MODE_FROM_API[mode] if mode is not None else None,
        occurred_on=date.fromisoformat(payload["occurredOn"]),
        occurred_at_time=time.fromisoformat(at) if at is not None else None,
        text=payload.get("text"),
        heard_from=payload.get("heardFrom"),
        others=payload.get("others"),
        visibility=CareLogVisibility(payload["visibility"]),
        people=[
            ("member", ref["memberId"]) if ref.get("memberId") is not None else ("guest", ref["guestId"])
            for ref in payload["people"]
        ],
        participants=list(payload.get("participants") or []),
    )


def row_of(draft: ReportCareDraft) -> PersonKey:
    return person_key(draft.member_id, draft.guest_id)


def lock_draft_report(session: Session, report: SmallGroupReport) -> None:
    """Lock the report's row (the submit takes the same lock) and refuse once it isn't a draft."""
    try:
        session.refresh(report, attribute_names=["status"], with_for_update=True)
    except InvalidRequestError as exc:  # deleted since it was loaded
        raise ReportGoneError from exc
    if report.status != ReportStatus.DRAFT:
        raise ReportSubmittedError


def check_row(report: SmallGroupReport, row: PersonKey) -> None:
    if row not in {person_key(a.member_id, a.guest_id) for a in report.attendances}:
        raise RowNotOnReportError


def queued_by(session: Session, report_id: int, user_id: str) -> list[ReportCareDraft]:
    """The writer's own queued entries on a report, oldest first."""
    return list(
        session.scalars(
            select(ReportCareDraft)
            .where(ReportCareDraft.report_id == report_id, ReportCareDraft.author_user_id == user_id)
            .order_by(ReportCareDraft.id)
        )
    )


def queued_one(session: Session, report_id: int, draft_id: int, user_id: str) -> ReportCareDraft | None:
    return session.scalars(
        select(ReportCareDraft).where(
            ReportCareDraft.id == draft_id,
            ReportCareDraft.report_id == report_id,
            ReportCareDraft.author_user_id == user_id,
        )
    ).one_or_none()


def queue_writers(session: Session, report_id: int) -> list[tuple[str, int, dict[str, list[str]]]]:
    """Each writer with queued entries on the report as (user id, member id, perms of their latest save)."""
    latest: dict[str, ReportCareDraft] = {}
    for draft in session.scalars(
        select(ReportCareDraft).where(ReportCareDraft.report_id == report_id).order_by(ReportCareDraft.id)
    ):
        previous = latest.get(draft.author_user_id)
        if previous is None or (draft.updated_at, draft.id) >= (previous.updated_at, previous.id):
            latest[draft.author_user_id] = draft
    return [(d.author_user_id, d.author_member_id, d.author_perms) for d in latest.values()]


def queue_draft(
    session: Session,
    report: SmallGroupReport,
    *,
    user_id: str,
    member_id: int,
    perms: dict[str, list[str]],
    fields: CareLogFields,
    row: PersonKey | None,
    draft_id: int | None,
    viewer: CareLogViewer,
    today: date,
    share_with_elders: bool = False,
    share_message: str | None = None,
) -> ReportCareDraft:
    """Create (`draft_id` None, with its `row`) or replace the writer's queued entry `draft_id`, validated
    as `POST /care-log` validates and committed. The entry is loaded under the report's lock, so one deleted
    meanwhile is `DraftGoneError`. Raises `ReportSubmittedError`, `CareLogInvalidError`,
    `PersonNotFoundError`, `RowNotOnReportError`, `TooManyQueuedError` or `DraftGoneError`."""
    lock_draft_report(session, report)
    draft: ReportCareDraft | None = None
    if draft_id is not None:
        draft = queued_one(session, report.id, draft_id, user_id)
        if draft is None:
            raise DraftGoneError
    fields = validate_fields(fields, today=today, previous=None)
    if share_with_elders and fields.status != CareLogStatus.DONE:
        raise CareLogInvalidError("not_done", "Only a done entry can be shared.")
    check_people(session, viewer, fields.people)
    check_participants(session, fields.participants)
    if draft is None:
        if row is None:
            raise RowNotOnReportError
        check_row(report, row)
        if len(queued_by(session, report.id, user_id)) >= MAX_QUEUED_PER_WRITER:
            raise TooManyQueuedError
        draft = ReportCareDraft(
            report_id=report.id,
            author_user_id=user_id,
            author_member_id=member_id,
            member_id=row[1] if row[0] == "member" else None,
            guest_id=row[1] if row[0] == "guest" else None,
        )
        session.add(draft)
    draft.payload = payload_of(fields)
    draft.author_perms = perms
    draft.share_with_elders = share_with_elders
    draft.share_message = share_message if share_with_elders else None
    draft.updated_at = datetime.now().astimezone()
    session.commit()
    return draft


def delete_draft(session: Session, report: SmallGroupReport, *, draft_id: int, user_id: str) -> None:
    lock_draft_report(session, report)
    draft = queued_one(session, report.id, draft_id, user_id)
    if draft is None:
        raise DraftGoneError
    session.delete(draft)
    session.commit()


def _failure(
    session: Session,
    draft: ReportCareDraft,
    reason: str,
    detail: str,
    writer_name: str,
    *,
    droppable: bool = False,
) -> QueuedEntryFailure:
    person = row_of(draft)
    owner = session.get(Member, person[1]) if person[0] == "member" else session.get(Guest, person[1])
    return QueuedEntryFailure(
        draft_id=draft.id,
        writer_member_id=draft.author_member_id,
        writer_name=writer_name,
        person=person,
        person_name=owner.name if owner is not None else "",
        reason=reason,
        detail=detail,
        droppable=droppable,
    )


def create_queued_entries(
    session: Session,
    report: SmallGroupReport,
    viewers: Mapping[str, CareLogViewer],
    *,
    today: date,
    drop_unreachable: bool = False,
    share_event_ids: list[int] | None = None,
    comment_event_ids: list[int] | None = None,
) -> list[CareLogEntry]:
    """Rule 68, inside the submit's transaction (no commit here): lock the report's queue, build every
    entry as its writer (their viewer, today's scopes), and only when all are valid add them and delete the
    queue. The row's person is the source as it was queued (`_apply_source` through `build_entry`), even
    if they've left the roster since. A failure raises `QueuedEntryFailure` and nothing was added by then;
    one that dropping won't resolve (not `droppable`) is raised first. With `drop_unreachable` the
    droppable ones are deleted instead and the rest is created; a non-droppable failure still raises.
    `viewers` has every writer in the queue (the caller builds it after the report's lock, which queue
    writes also take). Queued entries with `share_with_elders` are shared as their writer in the same
    transaction while sharing is enabled, with their `share_message` as the thread's first comment
    (care-sharing rule 22) on the side their stored perms give; the comment events' ids go to
    `comment_event_ids`."""
    drafts: Sequence[ReportCareDraft] = list(
        session.scalars(
            select(ReportCareDraft)
            .where(ReportCareDraft.report_id == report.id)
            .order_by(ReportCareDraft.id)
            .with_for_update()
        )
    )
    if not notification_settings.care_log_share_notifications_enabled and any(
        d.share_with_elders for d in drafts
    ):
        raise SharingDisabledAtSubmitError
    created_pairs: list[tuple[ReportCareDraft, CareLogEntry]] = []
    failures: list[QueuedEntryFailure] = []
    for draft in drafts:
        try:
            created_pairs.append((draft, _entry_of(session, report, draft, viewers, today)))
        except QueuedEntryFailure as failure:
            failures.append(failure)
    # A failure that dropping won't resolve is reported first, so the dialog never offers to drop
    # entries when that wouldn't let the submit through.
    blocking = [f for f in failures if not f.droppable]
    if blocking:
        raise blocking[0]
    if failures and not drop_unreachable:
        raise failures[0]
    entries = [entry for _, entry in created_pairs]
    session.add_all(entries)
    session.flush()
    if notification_settings.care_log_share_notifications_enabled:
        for draft, entry in created_pairs:
            if draft.share_with_elders and entry.status == CareLogStatus.DONE:
                event_id, comment_event_id = add_share_with_message(
                    session,
                    entry,
                    user_id=draft.author_user_id,
                    member_id=draft.author_member_id,
                    message=draft.share_message,
                    side="elders" if "all" in draft.author_perms.get("smallGroups", ()) else "leaders",
                )
                if share_event_ids is not None:
                    share_event_ids.append(event_id)
                if comment_event_ids is not None and comment_event_id is not None:
                    comment_event_ids.append(comment_event_id)
    for draft in drafts:
        session.delete(draft)  # the created ones become entries; the dropped ones are gone for good
    session.flush()
    return entries


def _entry_of(
    session: Session,
    report: SmallGroupReport,
    draft: ReportCareDraft,
    viewers: Mapping[str, CareLogViewer],
    today: date,
) -> CareLogEntry:
    """The entry a queued one becomes, as its writer, or a `QueuedEntryFailure`. A plan whose day has
    passed is still created (it becomes past due, *Record how it went*): that check is for queuing."""
    writer = session.get(Member, draft.author_member_id)
    writer_name = writer.name if writer is not None else ""
    viewer = viewers[draft.author_user_id]
    if writer is None or writer.user_id != draft.author_user_id:
        raise _failure(
            session,
            draft,
            "link",
            "The writer's account is no longer linked to their member.",
            writer_name,
            droppable=True,
        )
    can_see = can_see_draft(report, DraftViewer(writer.id, get_led_small_group_ids(session, writer.id)))
    if not can_see:
        raise _failure(
            session,
            draft,
            "not_visible",
            "The writer can no longer see this draft.",
            writer_name,
            droppable=True,
        )
    try:
        fields = validate_fields(
            fields_of_payload(draft.payload), today=today, previous=None, allow_past_plan=True
        )
        check_people(session, viewer, fields.people)
        check_participants(session, fields.participants)
    except CareLogInvalidError as exc:
        raise _failure(session, draft, exc.code, exc.message, writer_name) from exc
    except PersonNotFoundError as exc:
        raise _failure(
            session,
            draft,
            "people",
            "The writer can no longer log care about someone on it.",
            writer_name,
            droppable=True,
        ) from exc
    return build_entry(
        fields,
        author_user_id=draft.author_user_id,
        author_member_id=draft.author_member_id,
        source=SourceInput(CareLogSourceKind.ATTENDANCE, report_id=report.id, person=row_of(draft)),
    )
