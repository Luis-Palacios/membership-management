"""Writing prayer requests (prayer requests spec). Every write loads the request through the access
function (outside it, 404), locks its row and writes its stream event; the caller commits nothing
twice: each function commits once at its end."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.prayer.errors import (
    PrayerConflictError,
    PrayerForbiddenError,
    PrayerGroupNotFoundError,
    PrayerInvalidError,
    PrayerNotFoundError,
)
from membership_management.data.prayer.events import add_update
from membership_management.data.prayer.models import (
    PrayerRequest,
    PrayerRequestPerson,
    PrayerUpdateKind,
    PrayerVisibility,
)
from membership_management.data.prayer.queries import (
    prayer_changeable_condition,
    prayer_deletable_condition,
    prayer_visible_condition,
)
from membership_management.data.prayer.texts import clean_others, validated_text
from membership_management.data.small_groups.models import SmallGroup
from membership_management.data.small_groups.report_items import Segment
from membership_management.data.small_groups.results import PersonKey, person_key


class Loaded:
    """A request as the caller may use it: loaded through `prayer_visible_condition`, with what they may
    do to it decided by the same SQL (`prayer_changeable_condition`, `prayer_deletable_condition`)."""

    def __init__(self, request: PrayerRequest, can_change: bool, can_delete: bool) -> None:
        self.request = request
        self.can_change = can_change
        self.can_delete = can_delete


@dataclass(frozen=True)
class NewPrayerRequest:
    small_group_id: int | None
    requested_on: date
    segments: Sequence[Segment]
    others: str | None
    visibility: PrayerVisibility


def load_visible(session: Session, viewer: PrayerViewer, request_id: int, *, lock: bool = False) -> Loaded:
    """The request, or `PrayerNotFoundError` when it doesn't exist or the caller can't open it (rule 19).
    With `lock`, its row is locked until the transaction ends."""
    query = select(
        PrayerRequest,
        prayer_changeable_condition(viewer).label("can_change"),
        prayer_deletable_condition(viewer).label("can_delete"),
    ).where(PrayerRequest.id == request_id, prayer_visible_condition(viewer))
    if lock:
        query = query.with_for_update(of=PrayerRequest)
    row = session.execute(query).one_or_none()
    if row is None:
        raise PrayerNotFoundError
    return Loaded(row[0], bool(row[1]), bool(row[2]))


def require_change(loaded: Loaded) -> PrayerRequest:
    """Rule 20: whoever sees a request but may not change it gets a 403."""
    if not loaded.can_change:
        raise PrayerForbiddenError
    return loaded.request


def check_visibility(visibility: PrayerVisibility, small_group_id: int | None) -> None:
    """Rule 18: `group` is only offered with a group."""
    if visibility == PrayerVisibility.GROUP and small_group_id is None:
        raise PrayerInvalidError("visibility", "Invalid visibility: group needs a small group.")


def check_not_future(code: str, value: date, today: date) -> None:
    if value > today:
        raise PrayerInvalidError(code, f"Invalid {code}: it can't be in the future.")


def set_people(request: PrayerRequest, people: Sequence[PersonKey]) -> None:
    """Replace the tagged people with `people` (one row per person, the index of the text's tokens)."""
    wanted = list(dict.fromkeys(people))
    for row in list(request.people):
        if person_key(row.member_id, row.guest_id) in wanted:
            wanted.remove(person_key(row.member_id, row.guest_id))
        else:
            request.people.remove(row)  # delete-orphan removes the row
    for kind, person_id in wanted:
        request.people.append(
            PrayerRequestPerson(
                member_id=person_id if kind == "member" else None,
                guest_id=person_id if kind == "guest" else None,
            )
        )


def tagged_by(request: PrayerRequest) -> set[PersonKey]:
    return {person_key(p.member_id, p.guest_id) for p in request.people}


def create_request(
    session: Session, viewer: PrayerViewer, new: NewPrayerRequest, *, today: date
) -> PrayerRequest:
    """Add a request with no report (rules 1 and 3). The caller has checked `prayerRequest: create` and
    has a linked member. A group's requests are added by its leaders and `prayerRequest: all`."""
    if viewer.member_id is None:
        raise ValueError("a request needs its author's member")
    check_not_future("requested_on", new.requested_on, today)
    check_visibility(new.visibility, new.small_group_id)
    if new.small_group_id is not None:
        group = session.get(SmallGroup, new.small_group_id)
        if group is None or not (viewer.sees_all or group.id in viewer.led_group_ids):
            raise PrayerGroupNotFoundError
        if group.closed_at is not None:
            raise PrayerConflictError("group_closed", "This small group is closed.")
    text, people = validated_text(session, new.segments)
    request = PrayerRequest(
        small_group_id=new.small_group_id,
        requested_on=new.requested_on,
        text=text,
        others=clean_others(new.others),
        visibility=new.visibility,
        author_user_id=viewer.user_id,
        author_member_id=viewer.member_id,
    )
    set_people(request, people)
    session.add(request)
    session.flush()
    add_update(session, request, PrayerUpdateKind.CREATED, member_id=viewer.member_id)
    session.commit()
    return request


def update_request(
    session: Session,
    viewer: PrayerViewer,
    request_id: int,
    changes: Mapping[str, Any],
    *,
    today: date,
) -> Loaded:
    """Text and tags (only with no linked report, rule 8; 409 `report`), Others, visibility and
    `requested_on` (rule 20). `changes` holds only what the caller sent; a visibility change writes its
    event (rule 14)."""
    loaded = load_visible(session, viewer, request_id, lock=True)
    request = require_change(loaded)
    if "segments" in changes:
        if request.source_report_id is not None:
            raise PrayerConflictError(
                "report", "This prayer request is edited in its report: change the report's item."
            )
        text, people = validated_text(session, changes["segments"], previously_tagged=tagged_by(request))
        request.text = text
        set_people(request, people)
    if "others" in changes:
        request.others = clean_others(changes["others"])
    if "requested_on" in changes:
        check_not_future("requested_on", changes["requested_on"], today)
        if request.answered_on is not None and changes["requested_on"] > request.answered_on:
            raise PrayerInvalidError("requested_on", "Invalid requested_on: it can't be after the answer.")
        request.requested_on = changes["requested_on"]
    if "visibility" in changes and changes["visibility"] != request.visibility:
        check_visibility(changes["visibility"], request.small_group_id)
        previous = request.visibility
        request.visibility = changes["visibility"]
        add_update(
            session,
            request,
            PrayerUpdateKind.VISIBILITY_CHANGED,
            member_id=viewer.member_id,
            data={"from": previous.value, "to": request.visibility.value},
        )
    session.commit()
    return load_visible(session, viewer, request_id)


def delete_request(session: Session, viewer: PrayerViewer, request_id: int) -> None:
    """Rule 20: only a request with no report, by its author or `prayerRequest: all`; its updates go
    with it (the database cascades). 409 `report` for one that has a report."""
    loaded = load_visible(session, viewer, request_id, lock=True)
    request = require_change(loaded)
    if request.source_report_id is not None:
        raise PrayerConflictError(
            "report", "This prayer request belongs to a report: remove its item in the report."
        )
    if not loaded.can_delete:
        raise PrayerForbiddenError("Only its author can delete this prayer request.")
    session.delete(request)
    session.commit()
