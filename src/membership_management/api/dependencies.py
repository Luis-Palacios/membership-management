from collections.abc import Generator
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy.orm import Session

from membership_management.data.database import MembershipSessionLocal


def get_members_db() -> Generator[Session, Any, None]:
    db: Session = MembershipSessionLocal()
    try:
        yield db
    finally:
        db.close()


MembersSessionDep = Annotated[Session, Depends(get_members_db)]
