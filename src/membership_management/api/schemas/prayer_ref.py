from membership_management.api.schemas.base import CamelModel
from membership_management.data.prayer.models import PrayerAnswerKind, PrayerStatus


class PrayerRequestRefSchema(CamelModel):
    """What a report item says about its request (prayer requests rule 21): only for viewers who can see
    the request; the others get null, as before."""

    id: int
    status: PrayerStatus
    answer_kind: PrayerAnswerKind | None
