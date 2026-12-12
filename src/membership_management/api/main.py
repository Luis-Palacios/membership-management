import asyncio
import logging
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import QueuePool

# Registers every members-DB model before any query runs: relationships between domains (e.g.
# SmallGroupMember -> Member) resolve classes by name, and fail with "expression 'Member' failed to
# locate a name" if a route only imported one side.
import membership_management.data.models  # noqa: F401
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.config import api_settings
from membership_management.api.logging_config import configure_logging
from membership_management.api.middleware import (
    RequestLoggingMiddleware,
    RequestTimeoutMiddleware,
)
from membership_management.api.routers import (
    care_cases,
    care_log,
    care_log_conversations,
    guests,
    insights,
    internal,
    me,
    members,
    prayer_requests,
    report_care_drafts,
    report_conversations,
    small_group_reports,
    small_groups,
)
from membership_management.data.config import settings
from membership_management.data.database import engine as members_engine
from membership_management.data.rls import rls_bypass_reason
from membership_management.notifications import auth_server
from membership_management.notifications.config import notification_settings
from membership_management.worker.runner import run_forever

configure_logging()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    # anyio's thread-pool limiter is per-event-loop, so it can only be set
    # from inside a running event loop -- this startup hook is that place.
    # Bounds concurrent sync (`def`) route handlers/dependencies; see the
    # thread_pool_size comment in config.py.
    anyio.to_thread.current_default_thread_limiter().total_tokens = api_settings.thread_pool_size
    # The database's own tenant filter (RLS) is off for a role that owns the tables or bypasses it:
    # say so, but start (the application's filter still works, and a dev setup may run as `postgres`).
    try:
        reason = await anyio.to_thread.run_sync(rls_bypass_reason, members_engine)
        if reason:
            logger.warning("Row Level Security does not apply to this database role: %s", reason)
    except SQLAlchemyError:
        logger.warning("could not check whether Row Level Security applies to this role")
    # The email worker, embedded (EMBEDDED_WORKER, default on) while any email switch is on: one
    # thread through its own limiter, so it never takes a token from the pool above. Off = it runs as
    # its own process.
    stop_worker = threading.Event()
    worker: asyncio.Task[None] | None = None
    if notification_settings.worker_enabled and api_settings.embedded_worker:
        worker = asyncio.create_task(
            anyio.to_thread.run_sync(run_forever, stop_worker, limiter=anyio.CapacityLimiter(1))
        )
    yield
    if worker is not None:
        # Stops claiming; the thread finishes or releases the item in hand (the stop flag is checked
        # between items), then returns. Before disposing the engines it's still using.
        stop_worker.set()
        await worker
    # Also without the embedded worker: the comment and submit routes' fast path opens the client too. A no-op
    # when nothing opened it.
    auth_server.close()
    # Release this process's pooled connections on shutdown (e.g. SIGTERM
    # during a container redeploy/scale-down) instead of relying on the OS
    # to close the sockets once the process exits.
    members_engine.dispose()


app = FastAPI(
    title="Membership Management API",
    description="Church membership management: members, small groups and reports",
    summary="API for church membership management",
    version="1.0.0",
    debug=settings.debug,
    docs_url="/docs" if settings.environment == "local" else None,
    redoc_url="/redoc" if settings.environment == "local" else None,
    openapi_url="/openapi.json" if settings.environment == "local" else None,
    lifespan=lifespan,
)
app.add_middleware(RequestTimeoutMiddleware, timeout_seconds=api_settings.request_timeout_seconds)
if api_settings.cors_allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=api_settings.cors_allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH"],
        allow_headers=["Authorization", "Content-Type"],
    )
app.add_middleware(RequestLoggingMiddleware)
app.include_router(me.router)
app.include_router(members.router)
app.include_router(small_groups.router)
app.include_router(guests.router)
app.include_router(small_group_reports.router)
app.include_router(report_conversations.router)
app.include_router(care_log.router)
app.include_router(care_log_conversations.router)
app.include_router(care_cases.router)
app.include_router(prayer_requests.router)
app.include_router(report_care_drafts.router)
app.include_router(report_care_drafts.report_care_log_router)
app.include_router(insights.router)
app.include_router(internal.router)


@app.exception_handler(CodedHTTPError)
async def coded_error_handler(_request: Request, exc: CodedHTTPError) -> JSONResponse:
    # Same shape as any HTTPException, plus `code` and the error's extra fields.
    return JSONResponse(
        status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code, **exc.extra}
    )


@app.exception_handler(small_group_reports.DuplicateReportHTTPError)
async def duplicate_report_handler(
    _request: Request, exc: small_group_reports.DuplicateReportHTTPError
) -> JSONResponse:
    # Same shape as any HTTPException, plus the id so the staff app can link to the existing report.
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "existingReportId": exc.existing_report_id,
            "existingReportHeld": exc.existing_report_held,
        },
    )


@app.exception_handler(small_groups.GuestInAnotherGroupHTTPError)
async def guest_in_another_group_handler(
    _request: Request, exc: small_groups.GuestInAnotherGroupHTTPError
) -> JSONResponse:
    # Same shape as any HTTPException, plus the guest's other group so the staff app can ask to move them.
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "otherGroup": {
                "id": exc.other_group.id,
                "name": exc.other_group.name,
                "joinedAt": exc.other_group.joined_at.isoformat(),
            },
        },
    )


@app.exception_handler(report_conversations.StaleConversationHTTPError)
async def stale_conversation_handler(
    _request: Request, exc: report_conversations.StaleConversationHTTPError
) -> JSONResponse:
    # Same shape as any HTTPException, plus the current thread so the staff app re-renders from it.
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "conversation": exc.thread.model_dump(mode="json", by_alias=True)},
    )


@app.get("/")
async def root() -> dict[str, str]:
    return {"message": "Welcome to the Membership Management API!"}


def _check_database(name: str, db_engine: Engine) -> dict[str, object]:
    pool = db_engine.pool
    # engine.pool is statically typed as the abstract Pool base, which doesn't declare
    # size()/checkedout()/overflow() -- those live on QueuePool. create_pooled_engine()
    # (pooled_engine.py) passes pool_size/max_overflow/pool_use_lifo/pool_timeout, which SQLAlchemy
    # only accepts for its default QueuePool (no poolclass override), so this is always QueuePool
    # at runtime.
    assert isinstance(pool, QueuePool)  # noqa: S101 -- type-narrowing only, not a security check
    # Pool stats for this process only -- with multiple workers/replicas, each process reports its
    # own pool, not a combined total. Read before the ping below checks out a connection, so they
    # don't count the health check itself. A reachable DB with an exhausted pool (checked_out near
    # size + overflow) needs a different response (raise that DB's *_DB_POOL_SIZE/_MAX_OVERFLOW,
    # add replicas) than a DB that's actually down, even though both can make requests queue
    # behind the pool timeout.
    pool_stats = {
        "size": pool.size(),
        "checked_out": pool.checkedout(),
        "overflow": pool.overflow(),
    }
    try:
        with db_engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.exception("Health check failed: %s database unreachable", name)
        return {"status": "unreachable", "pool": pool_stats}
    return {"status": "ok", "pool": pool_stats}


@app.get("/health/live")
async def liveness_check() -> dict[str, str]:
    # Liveness for the container healthcheck (compose, ECS): answers as long as the process and its
    # event loop do. Deliberately touches no DB: when it fails, the orchestrator kills and replaces
    # the task, and a restart can't fix a members DB outage. async, so it runs on the
    # event loop instead of queuing behind slow sync routes in the capped thread pool, which would
    # get a busy but working process killed. /health below is the deep check, for diagnostics and
    # readiness.
    return {"status": "ok"}


@app.get("/health")
def health_check(response: Response) -> dict[str, object]:
    # The DB is pinged directly (not through a request session), so the body names it when it is
    # down. The worst case is about its connect timeout -- keep the load balancer's health-check
    # timeout above that.
    databases = {
        "members": _check_database("members", members_engine),
    }
    healthy = all(database["status"] == "ok" for database in databases.values())
    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "unavailable", "databases": databases}
