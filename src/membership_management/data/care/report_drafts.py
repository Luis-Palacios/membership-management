"""Care log entries queued from a draft report's attendance rows (care spec rules 65-68).

A queued entry is a `ReportCareDraft`: its writer's, and nobody else's. Submitting the report turns every
queued entry into a real care log entry in the same transaction (`create_queued_entries`, passed to
`submit_report` as its hook, since the small groups services can't import this package).
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import select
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
    build_entry,
    check_participants,
    check_people,
    validate_fields,
)
from membership_management.data.guests.models import Guest
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import ReportStatus, SmallGroupReport
from membership_management.data.small_groups.results import PersonKey, person_key

# Rule 66: how many entries one writer may queue on one report.
MAX_QUEUED_PER_WRITER = 20

_MODE_TO_API = {MeetingMode.IN_PERSON: "inPerson", MeetingMode.ONLINE: "online"}
_MODE_FROM_API = {value: mode for mode, value in _MODE_TO_API.items()}


class ReportSubmittedError(Exception):
    """The report is no longer a draft: its queue is gone and takes no writes (409 `submitted`)."""


class RowNotOnReportError(Exception):
    """The row the entry was queued from isn't on the report's attendance list (422 `row`)."""


class TooManyQueuedError(Exception):
    """The writer already has `MAX_QUEUED_PER_WRITER` queued entries on this report (422 `too_many`)."""


class QueuedEntryFailure(Exception):  # noqa: N818  (reads as the 422 it becomes)
    """One queued entry that can't become an entry at submit: nothing is submitted (422 `care_draft`).

    `reason` is the inner code: a `CareLogInvalidError` code, `people` (gone or out of scope), `link` (the
    writer's account no longer belongs to their member) or `retry` (queued while submitting)."""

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
    ) -> None:
        super().__init__(detail)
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
        "visibility": fields.visibility.value,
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
    session.refresh(report, attribute_names=["status"], with_for_update=True)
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
    row: PersonKey,
    draft: ReportCareDraft | None,
    viewer: CareLogViewer,
    today: date,
) -> ReportCareDraft:
    """Create (`draft` None) or replace a queued entry, validated as `POST /care-log` validates and
    committed. Raises `ReportSubmittedError`, `CareLogInvalidError`, `PersonNotFoundError`,
    `RowNotOnReportError` or `TooManyQueuedError`."""
    lock_draft_report(session, report)
    fields = validate_fields(fields, today=today, previous=None)
    check_people(session, viewer, fields.people)
    check_participants(session, fields.participants)
    if draft is None:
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
    draft.updated_at = datetime.now().astimezone()
    session.commit()
    return draft


def delete_draft(session: Session, report: SmallGroupReport, draft: ReportCareDraft) -> None:
    lock_draft_report(session, report)
    session.delete(draft)
    session.commit()


def _failure(
    session: Session, draft: ReportCareDraft, reason: str, detail: str, writer_name: str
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
    )


def create_queued_entries(
    session: Session,
    report: SmallGroupReport,
    viewers: Mapping[str, CareLogViewer],
    *,
    today: date,
) -> list[CareLogEntry]:
    """Rule 68, inside the submit's transaction (no commit here): lock the report's queue, build every
    entry as its writer (their viewer, today's scopes), and only when all are valid add them and delete the
    queue. The row's person is the source as it was queued (`_apply_source` through `build_entry`), even
    if they've left the roster since. The first failing entry raises `QueuedEntryFailure`; nothing was
    added by then."""
    drafts: Sequence[ReportCareDraft] = list(
        session.scalars(
            select(ReportCareDraft)
            .where(ReportCareDraft.report_id == report.id)
            .order_by(ReportCareDraft.id)
            .with_for_update()
        )
    )
    entries: list[CareLogEntry] = []
    for draft in drafts:
        writer = session.get(Member, draft.author_member_id)
        writer_name = writer.name if writer is not None else ""
        viewer = viewers.get(draft.author_user_id)
        if viewer is None:
            raise _failure(session, draft, "retry", "A new entry was queued while submitting.", writer_name)
        if writer is None or writer.user_id != draft.author_user_id:
            raise _failure(
                session,
                draft,
                "link",
                "The writer's account is no longer linked to their member.",
                writer_name,
            )
        try:
            fields = validate_fields(fields_of_payload(draft.payload), today=today, previous=None)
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
            ) from exc
        entries.append(
            build_entry(
                fields,
                author_user_id=draft.author_user_id,
                author_member_id=draft.author_member_id,
                source=SourceInput(CareLogSourceKind.ATTENDANCE, report_id=report.id, person=row_of(draft)),
            )
        )
    session.add_all(entries)
    for draft in drafts:
        session.delete(draft)
    session.flush()
    return entries
