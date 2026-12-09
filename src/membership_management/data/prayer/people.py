"""The people a request tags: one row per token in its text (as `small_group_report_item_people`)."""

from collections.abc import Sequence

from membership_management.data.prayer.models import PrayerRequest, PrayerRequestPerson
from membership_management.data.small_groups.results import PersonKey, person_key


def set_people(request: PrayerRequest, people: Sequence[PersonKey]) -> None:
    """Replace the tagged people with `people` (one row per person, the index of the text's tokens)."""
    wanted = list(dict.fromkeys(people))
    for row in list(request.people):
        key = person_key(row.member_id, row.guest_id)
        if key in wanted:
            wanted.remove(key)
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
