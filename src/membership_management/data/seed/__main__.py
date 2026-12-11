"""Seed the members DB: `uv run python -m membership_management.data.seed [--reset]`."""

import argparse
import sys
from datetime import date

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from membership_management.data.config import settings
from membership_management.data.database import MemberManagementBase
from membership_management.data.seed.runner import DEFAULT_RNG_SEED, SeedRefusedError, run


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="truncate every members-DB table first")
    parser.add_argument("--rng-seed", type=int, default=DEFAULT_RNG_SEED, help="change to get different data")
    parser.add_argument(
        "--today", type=date.fromisoformat, default=None, help="pin the reference date (YYYY-MM-DD)"
    )
    args = parser.parse_args()

    # As the owner role (MEMBERS_MIGRATION_DATABASE_URL, else the one URL): truncating needs it, and
    # counting every church's rows needs the role Row Level Security doesn't filter.
    engine = create_engine(str(settings.migration_database_url or settings.database_url))
    with Session(engine) as session:
        try:
            run(session, reset=args.reset, rng_seed=args.rng_seed, today=args.today)
        except SeedRefusedError as exc:
            sys.exit(str(exc))
        for table in MemberManagementBase.metadata.sorted_tables:
            print(f"{table.name}: {session.scalar(select(func.count()).select_from(table))}")


if __name__ == "__main__":
    main()
