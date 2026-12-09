"""A request's text: the same segments and tag rules as a report item (report tags rules 2, 3 and 7)."""

from collections.abc import Collection, Sequence

from sqlalchemy.orm import Session

from membership_management.data.prayer.errors import PrayerInvalidError
from membership_management.data.small_groups.models import ReportSection
from membership_management.data.small_groups.report_items import Segment, segments_to_text
from membership_management.data.small_groups.results import PersonKey
from membership_management.data.small_groups.services import (
    MAX_ITEM_LENGTH,
    MAX_TAGS_PER_ITEM,
    InactiveTagError,
    ReportItemsLimitError,
    ReportItemTooLongError,
    UnknownTagError,
    tagged_person_rows,
)

MAX_OTHERS_LENGTH = 200
MAX_NOTE_LENGTH = 2000

# The report item errors a text can raise; the router maps them like the report routes do (422 `tag`,
# 422 `items`).
TEXT_ERRORS = (ReportItemsLimitError, ReportItemTooLongError, UnknownTagError, InactiveTagError)


def validated_text(
    session: Session, segments: Sequence[Segment], *, previously_tagged: Collection[PersonKey] = ()
) -> tuple[str, list[PersonKey]]:
    """The stored text and the people it tags. Raises `PrayerInvalidError("text", ...)` when empty and the
    report item errors for too many tags, too long, an unknown or (newly tagged) inactive person.
    `previously_tagged` may stay tagged while inactive (an edit of a request that already tagged them)."""
    text, people = segments_to_text(segments)
    if not text:
        raise PrayerInvalidError("text", "A prayer request needs some text.")
    if len(people) > MAX_TAGS_PER_ITEM:
        raise ReportItemsLimitError(ReportSection.PRAYER)
    if len(text) > MAX_ITEM_LENGTH:
        raise ReportItemTooLongError(ReportSection.PRAYER)
    found = tagged_person_rows(session, people)
    if len(found) != len(people):
        raise UnknownTagError
    for person in people:
        if found[person].inactive and person not in previously_tagged:
            raise InactiveTagError(found[person].name)
    return text, people


def clean_others(others: str | None) -> str | None:
    """Rule 3: free text for people who aren't in the system; blank is none, at most 200 characters."""
    value = " ".join(others.split()) if others else None
    if value and len(value) > MAX_OTHERS_LENGTH:
        raise PrayerInvalidError("others", "Invalid others: it can be up to 200 characters.")
    return value or None
