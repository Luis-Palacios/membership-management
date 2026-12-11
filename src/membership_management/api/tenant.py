"""The tenant dependency: which church a request is for (multi-tenancy spec, *Contracts, Tenant context*).

Every tenant route has it (as a router dependency, after the JWT): it reads the `church` claim, finds
the `churches` row and sets the tenant context for the rest of the request, so every ORM query is
filtered by that church and every insert is filled in with it (`data/tenancy.py`).

- no `church` claim: 403 `no_active_church` (the person has no church yet, or the token predates it);
- a `church` with no row in `churches`: 409 `church_not_set_up` (auth-server knows it, the scripts that
  create churches haven't told this service yet).

It is `async` on purpose. A sync dependency runs in a worker thread, and a context variable set there
is gone when it returns; set in the request's own task it carries into every sync route and
dependency that follows (each runs in a copy of that context).
"""

from typing import Annotated

from fastapi import Depends
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import CurrentClaimsDep
from membership_management.data.churches.services import get_church
from membership_management.data.tenancy import ChurchContext, set_current_church


def _load_church(session: Session, church_id: str) -> ChurchContext | None:
    # The church row isn't tenant data, so this read needs no context yet.
    church = get_church(session, church_id)
    return ChurchContext.of(church) if church is not None else None


async def get_church_context(claims: CurrentClaimsDep, db: MembersSessionDep) -> ChurchContext:
    if not claims.church:
        raise CodedHTTPError(403, "You don't have access to a church yet.", "no_active_church")
    church = await run_in_threadpool(_load_church, db, claims.church)
    if church is None:
        raise CodedHTTPError(409, "This church isn't set up here yet.", "church_not_set_up")
    set_current_church(church)
    return church


ChurchContextDep = Annotated[ChurchContext, Depends(get_church_context)]
