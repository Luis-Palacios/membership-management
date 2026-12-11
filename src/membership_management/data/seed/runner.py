import random
from datetime import date, datetime, time

from sqlalchemy import Table, exists, select, text
from sqlalchemy.orm import Session

# Registers every model, so cross-domain relationship()s resolve and reset() sees every table.
import membership_management.data.models  # noqa: F401
from membership_management.data.churches.models import Church
from membership_management.data.churches.services import get_church, upsert_church
from membership_management.data.config import settings
from membership_management.data.database import MemberManagementBase
from membership_management.data.seed.care import seed_care_log
from membership_management.data.seed.care_cases import seed_cares
from membership_management.data.seed.care_conversations import seed_care_conversations
from membership_management.data.seed.context import MANAGUA_TZ, SeedContext, Seeder
from membership_management.data.seed.guests import seed_guests
from membership_management.data.seed.inactive_guests import seed_inactive_guests
from membership_management.data.seed.inactive_members import seed_inactive_members
from membership_management.data.seed.insights import seed_insights
from membership_management.data.seed.members import seed_members
from membership_management.data.seed.no_meeting_weeks import seed_no_meeting_week
from membership_management.data.seed.prayer import seed_prayer
from membership_management.data.seed.report_drafts import seed_report_drafts
from membership_management.data.seed.report_items import seed_guest_tags_in_member_reports
from membership_management.data.seed.small_group_report_conversations import seed_report_conversations
from membership_management.data.seed.small_group_reports import seed_small_group_reports
from membership_management.data.seed.small_groups import seed_small_groups
from membership_management.data.tenancy import ChurchContext, use_church

# Run in this order: each seeder may read rows added by the ones before it.
SEEDERS: list[Seeder] = [
    seed_members,
    seed_small_groups,
    seed_small_group_reports,
    seed_report_conversations,
    # Last: its groups, guests and reports are extra rows, so the seeders above keep their output.
    seed_guests,
    # Needs the guests: some member-group reports tag them.
    seed_guest_tags_in_member_reports,
    # After everything: new members with closed periods only, so no seeded row changes.
    seed_inactive_members,
    # Marks a past week church-wide: needs every group's reports in it, guest groups' included.
    seed_no_meeting_week,
    # Last: extra guests, periods and attendance lines only, so no seeded row changes.
    seed_inactive_guests,
    # Last: replaces two reports, once every seeder that reads them has run.
    seed_report_drafts,
    # Last of all: entries only, reading the reports, items, guests and the conversations' elders.
    seed_care_log,
    # Part 2: cares, moving three of the care log's entries inside the story's care.
    seed_cares,
    # Care-sharing Part 2: two conversations on entries outside a care (adds one entry).
    seed_care_conversations,
    # Extra members only: one example of each reason of *People to check on*.
    seed_insights,
    # Last of all: a request for each recent prayer item (links them), plus three without a report.
    seed_prayer,
]

DEFAULT_RNG_SEED = 2026
SEED_CHURCH_ID = "petra-managua"


class SeedRefusedError(Exception):
    """Seeding would touch a production DB or overwrite existing data."""


def run(
    session: Session, *, reset: bool = False, rng_seed: int = DEFAULT_RNG_SEED, today: date | None = None
) -> None:
    """Seed every table in one transaction; nothing is committed if any seeder fails."""
    if settings.environment == "production":
        raise SeedRefusedError("Refusing to seed a production database.")
    if reset:
        _truncate_all(session)
    elif _has_data(session):
        raise SeedRefusedError("The members DB already has data; pass --reset to wipe it first.")

    # The demo church is Petra Managua (multi-tenancy spec, rule 3), the row the migration seeds. A
    # database without it (never migrated through that revision) gets one with guest groups on.
    church = get_church(session, SEED_CHURCH_ID) or upsert_church(
        session,
        SEED_CHURCH_ID,
        timezone="America/Managua",
        guest_groups_enabled=True,
        report_reminder_day=6,
        report_reminder_time=time(8, 0),
    )
    ctx = SeedContext(
        session=session,
        rng=random.Random(rng_seed),  # noqa: S311 -- reproducible test data, not crypto
        # Managua's date, not UTC's: in the evening UTC is already tomorrow, and times capped at
        # "today 08:00" would land in the future.
        today=today or datetime.now(tz=MANAGUA_TZ).date(),
    )
    with use_church(ChurchContext.of(church)):
        for seeder in SEEDERS:
            seeder(ctx)
        session.commit()


def _data_tables() -> list[Table]:
    # Every table on the metadata but `churches` (settings, not data), so new tables are covered
    # automatically. alembic_version isn't on it, so the migration state survives.
    return [t for t in MemberManagementBase.metadata.sorted_tables if t.name != Church.__tablename__]


def _truncate_all(session: Session) -> None:
    tables = ", ".join(f'"{table.name}"' for table in _data_tables())
    session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


def _has_data(session: Session) -> bool:
    return any(session.scalar(select(exists().select_from(table))) for table in _data_tables())
