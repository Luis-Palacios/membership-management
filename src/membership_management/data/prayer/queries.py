"""Selects and conditions over prayer requests. `prayer_visible_condition` is the access function."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, and_, exists, false, func, or_, select, true

from membership_management.data.guests.models import Guest
from membership_management.data.guests.queries import guest_name_match
from membership_management.data.members.models import Member
from membership_management.data.members.queries import member_name_match
from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.prayer.models import (
    PrayerRequest,
    PrayerRequestPerson,
    PrayerStatus,
    PrayerVisibility,
)
from membership_management.data.small_groups.models import SmallGroup

# Rule 15: a `praying` request with no activity for 8 weeks needs an update.
NEEDS_UPDATE_DAYS = 56
# A stored tag, `@{member:12}` or `@{guest:3}` (POSIX regex for Postgres).
TAG_REGEX = r"@\{(member|guest):[0-9]+\}"


def prayer_visible_condition(viewer: PrayerViewer) -> ColumnElement[bool]:
    """Rule 19 over `prayer_requests`, from rule 18: who can open a request. `prayerRequest: all` sees
    every request; otherwise `prayerRequest: view` and one of: the author, `allLeaders`, or `group` with
    the request's group among the groups the caller leads. `private` is for `all` and the author.
    Whoever is tagged in a request isn't hidden from it (rule 19)."""
    if not viewer.can_view:
        return false()
    if viewer.sees_all:
        return true()
    audience: list[ColumnElement[bool]] = [
        PrayerRequest.author_user_id == viewer.user_id,
        PrayerRequest.visibility == PrayerVisibility.ALL_LEADERS,
    ]
    if viewer.led_group_ids:
        audience.append(
            and_(
                PrayerRequest.visibility == PrayerVisibility.GROUP,
                PrayerRequest.small_group_id.in_(viewer.led_group_ids),
            )
        )
    return or_(*audience)


def prayer_changeable_condition(viewer: PrayerViewer) -> ColumnElement[bool]:
    """Rule 20: who changes a request (status, updates, visibility, Others, text when rule 8 allows):
    `prayerRequest: update` and the author, a leader of its group, or `prayerRequest: all`. Always
    read together with `prayer_visible_condition` (whoever changes a request sees it)."""
    if not viewer.can_update:
        return false()
    if viewer.sees_all:
        return true()
    allowed: list[ColumnElement[bool]] = [PrayerRequest.author_user_id == viewer.user_id]
    if viewer.led_group_ids:
        allowed.append(PrayerRequest.small_group_id.in_(viewer.led_group_ids))
    return or_(*allowed)


def prayer_deletable_condition(viewer: PrayerViewer) -> ColumnElement[bool]:
    """Rule 20: only a request with no report, by the author or `prayerRequest: all`. Deleting is a change,
    so it needs `prayerRequest: update` too, as the route does."""
    if not viewer.can_update:
        return false()
    return and_(
        PrayerRequest.source_report_id.is_(None),
        true() if viewer.sees_all else PrayerRequest.author_user_id == viewer.user_id,
    )


def can_open_query(viewer: PrayerViewer, request_id: int) -> Select:
    """One row when the request exists and the caller can open it (rule 19: otherwise it isn't there)."""
    return select(PrayerRequest.id).where(PrayerRequest.id == request_id, prayer_visible_condition(viewer))


def needs_update_cutoff(today: date, timezone: str) -> datetime:
    """Rule 15: the instant before which a request's last activity is at least 56 church days old (by
    church date). A request active on `today - 56` is stale; one active on `today - 55` is not."""
    return datetime.combine(today - timedelta(days=NEEDS_UPDATE_DAYS - 1), time.min, ZoneInfo(timezone))


def needs_update_condition(cutoff: datetime) -> ColumnElement[bool]:
    """A `praying` request gone quiet, its group (if any) still open (rule 15)."""
    open_group = or_(
        PrayerRequest.small_group_id.is_(None),
        exists().where(SmallGroup.id == PrayerRequest.small_group_id, SmallGroup.closed_at.is_(None)),
    )
    return and_(
        PrayerRequest.status == PrayerStatus.PRAYING, PrayerRequest.last_activity_at < cutoff, open_group
    )


def search_condition(text: str) -> ColumnElement[bool]:
    """Rule 24: the request's text or the name of someone tagged in it, ignoring case and accents."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    # The stored text holds `@{member:id}` tokens, not names: search the words around them only, so
    # "member" doesn't match every request that tags someone. Tagged people match by name below.
    plain_text = func.regexp_replace(PrayerRequest.text, TAG_REGEX, "", "g")
    in_text = func.unaccent(plain_text).ilike(func.unaccent(f"%{escaped}%"), escape="\\")
    member_tagged = exists().where(
        PrayerRequestPerson.prayer_request_id == PrayerRequest.id,
        PrayerRequestPerson.member_id == Member.id,
        member_name_match(text),
    )
    guest_tagged = exists().where(
        PrayerRequestPerson.prayer_request_id == PrayerRequest.id,
        PrayerRequestPerson.guest_id == Guest.id,
        guest_name_match(text),
    )
    return or_(in_text, member_tagged, guest_tagged)
