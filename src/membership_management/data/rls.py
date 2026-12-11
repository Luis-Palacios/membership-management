"""Row Level Security (multi-tenancy spec, rules 26-29): the net under the application's own filter.

Every tenant table has one policy, `tenant_isolation`:

    USING (church_id = current_setting('app.church_id', true))
    WITH CHECK (church_id = current_setting('app.church_id', true))

The application role connects with no `BYPASSRLS`, owns nothing, and every transaction sets
`app.church_id` (`data/database.py`, from the tenant context). A query that forgets the church, or runs
with none set, sees no rows (`current_setting` is NULL or empty, and no `church_id` equals that).

RLS is `ENABLE`d, not `FORCE`d: the owner role (the one that runs migrations and the seed) is the only
one that bypasses it, which is what lets a backfill touch every church. The app role never owns a table.
"""

from sqlalchemy import Engine, text

POLICY_NAME = "tenant_isolation"
SETTING = "app.church_id"

# The tables without RLS, and why: the one place this is written down. The coverage test
# (tests/test_rls_coverage.py) fails for any other table that lacks `church_id`, RLS or its policy.
NO_RLS_TABLES: dict[str, str] = {
    "churches": (
        "the worker reads every church to find work, and the tenant dependency reads one before any "
        "church is set. The app role may also write it: PUT /internal/churches/{id} creates and "
        "updates churches through the API (the rule-28 wording 'select only' would need that route "
        "to run as another role)."
    ),
    "outbox_events": (
        "worker-only: each event carries church_id and is handled in a transaction with that church set"
    ),
    "alembic_version": "migration bookkeeping, no tenant data",
}

POLICY_CONDITION = f"church_id = current_setting('{SETTING}', true)"


def rls_bypass_reason(engine: Engine) -> str | None:
    """Why Row Level Security would not filter this engine's connections (a superuser, a BYPASSRLS role,
    or one that owns the tables), or None when it does. For a warning at startup: the net is silently
    off when the API runs as the owner."""
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT rolsuper, rolbypassrls, "
                "EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'members' "
                "AND tableowner = current_user) AS owns "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).one_or_none()
    if row is None:
        return None
    if row.rolsuper or row.rolbypassrls:
        return "the role is a superuser or has BYPASSRLS"
    if row.owns:
        return "the role owns the tables"
    return None
