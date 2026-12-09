"""Who sees and who changes a prayer request (prayer requests rules 18 to 20), as plain data. Pure: no
database, no HTTP.

`api/prayer_access.py` builds a `PrayerViewer` from the caller's permissions and the groups their member
leads; `queries.prayer_visible_condition` and `queries.prayer_changeable_condition` are the one place
that turns it into SQL, and every route, list, count, report pill and timeline row uses those, so they
can't disagree.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class PrayerViewer:
    """The caller, as far as prayer requests are concerned.

    `sees_all` is `prayerRequest: all` (admins and elders), `can_view` is `prayerRequest: view` and
    `can_update` is `prayerRequest: update`. `led_group_ids` are the groups the caller's member leads or
    co-leads now (or led when the group closed, the small group scope's rule): a leader who steps down
    loses them on the next request, because it is read on every request.
    """

    user_id: str
    member_id: int | None
    sees_all: bool
    can_view: bool
    can_update: bool
    led_group_ids: frozenset[int] = frozenset()
