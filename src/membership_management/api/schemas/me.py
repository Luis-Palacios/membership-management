from membership_management.api.schemas.base import CamelModel
from membership_management.data.small_groups.models import SmallGroupRole


class MeMemberSchema(CamelModel):
    id: int
    name: str


class MeLeadSchema(CamelModel):
    small_group_id: int
    name: str
    role: SmallGroupRole


class MeFeaturesSchema(CamelModel):
    guest_groups: bool
    care_log_sharing: bool


class MeChurchSchema(CamelModel):
    id: str
    timezone: str


class MeSchema(CamelModel):
    user_id: str
    # The caller's roles in the current church, display only.
    roles: list[str]
    member: MeMemberSchema | None
    leads: list[MeLeadSchema]
    church: MeChurchSchema
    features: MeFeaturesSchema
