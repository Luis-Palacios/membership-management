"""Rows of a request's stream (rule 14) and its activity clock (rule 15). Models only, so the report sync
(called from `small_groups/services.py`) can use it without importing the services."""

from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from membership_management.data.prayer.models import PrayerRequest, PrayerRequestUpdate, PrayerUpdateKind


def add_update(
    session: Session,
    request: PrayerRequest,
    kind: PrayerUpdateKind,
    *,
    member_id: int | None,
    text: str | None = None,
    data: dict[str, Any] | None = None,
) -> PrayerRequestUpdate:
    """A row in the stream. It doesn't touch `last_activity_at`: `touch` does, for the kinds that count."""
    update = PrayerRequestUpdate(
        prayer_request_id=request.id,
        kind=kind,
        text=text,
        data=data or {},
        author_member_id=member_id,
    )
    session.add(update)
    return update


def touch(request: PrayerRequest) -> None:
    """Activity (rule 15): created, an update, *Still praying*, a status change. Never moves back."""
    request.last_activity_at = func.now()
