# Roadmap (near-term)

This is lightweight scaffolding, not the full detailed implementation plan (that comes later). See `docs/ARCHITECTURE.md` for the target end-state this is working toward.

## Next steps
1. ~~FastAPI endpoints on top of the legacy `data/assimilation` module (membership applications).~~ **Removed** with the legacy SQL Server connection (`docs/specs/remove-legacy-db.md` in the workspace repo). If applications come back, they come back as a native feature with their own spec.
2. **Open decision, revisit:** routes currently call `services.py` functions directly (no repository abstraction). This works fine so far; revisit only if the service layer stops being a sufficient seam between FastAPI and SQLAlchemy. Weigh against how much this is a learning exercise vs. a small app that doesn't need the extra layer.
3. Basic automated deploy on push (GitHub Actions).
4. ~~Role gating and leader scoping (Phase 9).~~ **Done**, replaced by `docs/specs/roles-and-permissions.md` in the workspace repo: every route checks a permission from the JWT's `perms`, never a role name (`docs/ARCHITECTURE.md`, *Permissions*; `docs/ROLES-PERMISSIONS-API-HANDOFF.md`).

## Database access

The data layer intentionally uses synchronous SQLAlchemy (psycopg). Routes that
perform blocking database work must be regular `def` handlers, so FastAPI runs them in its
worker threadpool rather than blocking the event loop. Do not migrate to SQLAlchemy asyncio until
measured database latency and concurrent request volume exhaust the worker pool, or an endpoint
needs to overlap database I/O with other remote I/O. That migration would require an async
engine and session factories, and awaitable query helpers, services and API callers.

## Not started / later
- Docker/Kubernetes/Terraform deployment.
- Caching, logging, email/WhatsApp notifications.
