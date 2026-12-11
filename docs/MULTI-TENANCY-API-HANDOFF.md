# Multi-tenancy: membership-management changes

Handoff spec for the membership-management side of **multi-tenancy**. Read the cross-repo spec
first: `../docs/specs/multi-tenancy.md` (workspace folder `members-management/docs/specs/`). It
holds the rules (numbered below as *rule N*) and the contracts; this file is only what changes in
this API, and where the build deviates.

**What this repo does, part 1 (this branch):** the church becomes the tenant. A `churches` table
holds the settings that were environment variables; every table gets `church_id`; composite keys
make a cross-church reference impossible; the JWT's `church` claim sets a tenant context that the
ORM filters and fills; the worker runs church by church. **Part 2** (Row Level Security on every
tenant table, the `members_app` role, `MEMBERS_MIGRATION_DATABASE_URL`) is stages 7-10 on the same
branch; its decisions are under *Part 2 decisions*.

> **Parallel with auth-server.** The contract (JWT claims, internal routes, church ids) is fixed
> by the spec, so nothing here waits for auth-server. Deploy order: spec, *Deploy*.

Work through it **stage by stage**, one reviewable commit per stage, on `feature/multi-tenancy`.
Each stage passes `uv run ruff check .`, `uv run ty check`, `uv run alembic check` and the tests
(`uv run python -m unittest discover -s tests`; the DB tests need `CARE_TEST_DATABASE_URL`, a
scratch database migrated to head).

## Progress (handoff log)

Part 1:

| Stage | Status | Commit |
| --- | --- | --- |
| 1. `churches` table, seed, model and service | [x] | 3643df0 |
| 2. `church_id` on every table, the tenant context, claims, `/me`, church settings from the row, the worker's context | [x] | adf358d |
| 3. Per-church unique constraints and composite keys | [x] | 34bcac2 |
| 4. Church-aware worker, notifications and auth-server calls | [x] | cfaacde |
| 5. Internal routes (`PUT /internal/churches/{id}`, accepted-invite) and the seed | [x] | 2ba7f4c |
| 6. Docs | [x] | f70d5c8 |

Part 2 (the app role is the existing `members_app`, see *Part 2 decisions*):

| Stage | Status | Commit |
| --- | --- | --- |
| 7. RLS and one `tenant_isolation` policy per tenant table (migration `b8d4e6a2c917`), the no-RLS list in `data/rls.py` | [x] | 9d85694 |
| 8. `app.church_id` set by a session `after_begin` hook (and re-synced on context change, savepoint rollback, flush) | [x] | 577841f |
| 9. The coverage test and the RLS tests, run as the app role; a startup warning when the role bypasses RLS | [x] | fe3fc18 |
| 10. `MEMBERS_MIGRATION_DATABASE_URL` (Alembic and the seed use the owner), local setup, docs | [x] | b2e4778 |

### Decisions and deviations

- **Tenant tables (47, every table but `churches` and `alembic_version`):** care_case_events,
  care_case_links, care_case_owners, care_case_people, care_case_reads, care_case_revisions, care_cases,
  care_log_conversation_comment_revisions, care_log_conversation_comments,
  care_log_conversation_notify_state, care_log_conversation_reads, care_log_conversations,
  care_log_entries, care_log_entry_note_revisions, care_log_entry_notes, care_log_entry_participants,
  care_log_entry_people, care_log_entry_revisions, care_log_entry_share_recipients,
  care_log_entry_shares, guest_status_changes, guests, member_status_changes, members,
  notification_deliveries, notification_preferences, outbox_events, prayer_request_people,
  prayer_request_updates, prayer_requests, report_care_drafts, report_conversation_comment_revisions,
  report_conversation_comments, report_conversation_notify_state, report_conversation_reads,
  report_conversations, report_reminder_runs, small_group_members, small_group_no_meeting_weeks,
  small_group_report_attendances, small_group_report_item_people, small_group_report_items,
  small_group_reports, small_group_roster_positions, small_group_watch_opt_outs, small_groups,
  user_notifications.
- **Composite keys.** Every table with an `id` has `uq_<table>_church_id_id UNIQUE (church_id, id)`.
  Every FK is `(x_id, church_id) -> (id, church_id)` with the old name; the `(id, audience)` pair on
  `small_groups` is `(church_id, id, audience)`, and `small_group_members` has both FKs. `ON DELETE SET
  NULL` is `SET NULL (x_id)`. `notification_preferences` PK is `(church_id, user_id, category, channel)`,
  `report_reminder_runs` PK `(church_id, week_start)`; the six id-less link tables
  (care_log_conversation_notify_state, care_log_conversation_reads, report_conversation_notify_state,
  report_conversation_reads, care_log_entry_share_recipients, small_group_watch_opt_outs) have
  `ix_<table>_church_id`. Per-church uniques keep their names: members `user_id`, `legacy_id`,
  `lower(email)`; guests `legacy_id`; the small group member partial indexes; roster positions; report
  attendances, items, tags; conversations; deliveries and entries per source event; and so on.
- **Deviations from the spec's text:**
  - `church_id` is filled by a Python-side column default (the tenant context), not a `before_insert` hook:
    it also covers Core inserts. `from_select` upserts and raw SQL name it themselves.
  - `church_today()`, `church_now()` and `church_date()` take an optional `timezone`, defaulting to the
    current church's.
  - No FK from `church_id` to `churches` (the spec doesn't ask for one, the worker and seed create rows in
    either order); no separate single-column index where `UNIQUE (church_id, id)` already leads.
  - The tenant dependency is `async` and reads the church with the request's own session, so a context
    variable set there reaches the sync routes.
  - The migration seeds `petra-managua` with fixed production values (see *Review fixes*), not from the
    environment. The settings classes no longer have the old fields.
  - `church_id` was added with a server default for the backfill, then the default dropped.
  - The composite keys migration works by reflection (no list of tables); `alembic check` is clean.
  - Worker claims, throttles and purges are per church; `claim()` requires `church_id`. The care owners
    cache is per church. `GET /me` is a tenant route (403 without a church).
  - Migration `a7d3c5e1f942` (prayer backfill) copies `church_id` when the column exists, so its test
    still runs on the current schema.
- **Checks run (scratch DB `mt-scratch` on the local server):** `alembic check` clean; `downgrade -1` and
  `upgrade head` round-trip for the `church_id` and the composite-keys migrations, also on a copy of the
  dev DB with real data (55 members, 7 outbox events; all backfilled to `petra-managua`).
- **For the other repos:**
  - staff-app reads the new `/me` and the error codes `no_active_church` and `church_not_set_up`.
  - auth-server serves the `church` query / `churchId` body above and adds the `church` claim and
    `roles`. `reportReminderDay` is an ISO weekday, **1-7** (1 Monday, 6 Saturday, 7 Sunday), and
    `reportReminderTime` is a local `HH:MM` with no UTC offset (422 otherwise).
  - management-infra / deploy: **after `d2b7f09a5e41` and `f1a9c3e7b520` an old API or worker fails
    every insert and upsert** (no `church_id`, composite conflict targets). Stop the old
    membership-management service (API and worker, scale to 0) **before** the migrate task runs, then
    start the new version. The migrate task needs no church variables.

### Review fixes

- Seed: `c4e8a1d7f203` no longer reads the environment. It inserts `petra-managua` with timezone
  `America/Managua`, guest groups **on**, reminder day 6 (ISO Saturday), time 08:00.
  `PUT /internal/churches/petra-managua` changes them later. `.env.example` and ARCHITECTURE say so.
- ISO weekdays 1-7 kept for `reportReminderDay` (schema and CHECK).
- Pending deliveries: `notifications/sending.py` sends `{**payload, "churchId": row.church_id}`, so
  deliveries queued before the deploy still carry the church (test: `PendingDeliveryChurchTest`).
- `ChurchSettingsSchema.report_reminder_time` refuses a time with a UTC offset (422).

## Contract

### Claims, errors, `GET /me`

- `AuthClaims` = `{ sub, church: str | None, roles: list[str] = [], perms = {} }`. `role` is gone.
- A request to a tenant route with no `church` claim is **403** `no_active_church`; a `church` with
  no `churches` row is **409** `church_not_set_up`. Both carry `code`. Not tenant routes: `/health*`,
  `/internal/*`, `/`.
- `GET /me` → `{ userId, roles, member, leads, church: { id, timezone }, features: { guestGroups,
  careLogSharing } }`. `role` (singular) is gone; `features.guestGroups` comes from the church row.

### Internal routes

- `PUT /internal/churches/{id}`, body `{ timezone, reportReminderDay, reportReminderTime,
  guestGroupsEnabled }` (`X-Internal-Token`): creates or updates the row; 400 `invalid_timezone`.
- `POST /internal/member-links/accepted-invite`, body `{ churchId, userId, email }`; `churchId` is
  required and the email matches that church's members only.

### Calls to auth-server

- `GET /internal/users/with-permission?church=<id>&permission=…`
- `POST /internal/users/permissions` `{ churchId, userIds }`
- Email and push payloads (`POST /internal/notifications`) carry `churchId`.

## Part 2 (RLS, stages 7-10)

Notes from the part 1 review (all handled in stages 8-10, kept for the record):

- Set `app.church_id` in a session `after_begin` hook, from the context variable, not once at the
  start of the request: the tenant dependency reads `churches` first, and some routes commit
  mid-request (e.g. `link_member_by_accepted_invite`), which starts a new transaction.
- The `a7d3c5e1f942` backfill test and the `data/seed/__main__.py` table counts will need a church
  set while running as `membership_app`.
- An uncorrelated `exists()` isn't covered by the ORM criteria; RLS covers it.
- The composite many-to-one relationships from `tenant_keys.py` would null `church_id` if one is set
  to `None` in the ORM. Nothing does today; keep it that way.

Spec rules 26-29, *Contracts, Database roles*. Built in stages 7-10, see below.

### Part 2 decisions

- **The app role is `members_app`, not `membership_app`.** It already exists in production RDS and
  in the local compose Postgres (`management-infra/postgres/rds/setup-databases.sh`,
  `postgres/initdb/01-databases.sh`, not edited): `members_owner` owns the database and the tables and
  runs migrations; `members_app` has CONNECT, schema USAGE and, through `ALTER DEFAULT PRIVILEGES FOR
  ROLE members_owner`, SELECT/INSERT/UPDATE/DELETE on every table the owner creates and USAGE/SELECT
  on sequences. A plain role: no BYPASSRLS, no ownership.
- **No grants in the migration.** The default privileges already cover every new table, so the
  migration names no role (nothing to configure). A table the owner created before the default
  privileges existed would need a one-off `GRANT`; not the case in prod or in compose.
- **`churches` keeps write access for the app role.** `PUT /internal/churches/{id}` creates and
  updates churches through the API, so `members_app` needs INSERT/UPDATE on it. The spec's "select
  only" would need that route to run as another role; kept simple, written in `NO_RLS_TABLES`. It
  holds no tenant data, only settings, and the route is behind the internal token.
- **RLS is ENABLEd, not FORCEd.** The owner role (migrations, the backfills, the seed) must bypass it
  (spec rule 27), and FORCE would filter the owner too. Safe because the app role owns no table; a test
  checks that, and the API logs a warning at startup if its role is a superuser, has BYPASSRLS or
  owns the tables (`rls_bypass_reason`).
- **One policy per table**, named `tenant_isolation`: `USING (church_id = current_setting('app.church_id',
  true))` and the same `WITH CHECK`. 46 tables. Without RLS, listed with reasons in
  `data/rls.py::NO_RLS_TABLES`: `churches`, `outbox_events` (worker-only; its rows are handled with
  the church set), `alembic_version`.
- **`app.church_id` is set by the session**, not the dependency: `after_begin` sets it when a
  transaction begins, and it is set again before the next statement or flush when the tenant context
  changed since (`use_church` inside a transaction the dependency began before the church was known;
  `link_member_by_accepted_invite`) or a rolled-back savepoint undid it. It is remembered in
  `session.info`, so a transaction costs one extra statement. No church in the context sets `''`: no
  rows. The worker needs nothing else: every transaction runs inside `use_church`.
- **`MEMBERS_MIGRATION_DATABASE_URL`** (optional): Alembic's `env.py` and the seed use it when set,
  else `MEMBERS_DATABASE_URL`. The prod migrate task already receives the owner's URL as
  `MEMBERS_DATABASE_URL`, so it works unchanged (and the app's service gets the `members_app` URL as
  `MEMBERS_DATABASE_URL`: that is the one change for infra, below). The seed uses the owner because
  it truncates and counts every church.
- **Tests run as the app role.** `CARE_TEST_DATABASE_URL` must be a role without BYPASSRLS that owns
  nothing (`tests/test_rls.py` fails otherwise) on a scratch database migrated as the owner. The
  `a7d3c5e1f942` backfill test needed no change (the session sets the church).

### What management-infra needs

- **No infra change.** Production already connects as `members_app` (`put-app-secrets.sh`), the
  migrate task already runs as the owner, and `setup-databases.sh` / `01-databases.sh` need nothing.
- **The real risk is an old task still running after `b8d4e6a2c917`.** Old code never sets
  `app.church_id`, so under RLS it reads zero rows and every write fails `WITH CHECK`. The same holds
  for the `church_id` migrations before it (old inserts have no `church_id`). So: scale the old API and
  worker to 0 **before** the migrate task, then start the new version (management-infra's runbook
  already says so, PR #35).

### Local setup (the user does this; nothing here touched the dev DB or `.env`)

The compose init script (`01-databases.sh`) only runs on an empty volume, so the existing dev Postgres
(`my-postgres`, database `ekklesiaio-members-management`, owned by the superuser `postgres`) needs the
app role created by hand. Simplest, reusing `postgres` as the owner (a superuser bypasses RLS, which
is what the owner should do):

```sql
-- as postgres, connected to the postgres database
CREATE ROLE members_app LOGIN PASSWORD '<choose one>';
GRANT CONNECT ON DATABASE "ekklesiaio-members-management" TO members_app;

-- as postgres, connected to "ekklesiaio-members-management"
GRANT USAGE ON SCHEMA public TO members_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO members_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO members_app;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO members_app;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO members_app;
```

Then in `.env` (the app runs as `members_app`, Alembic and the seed as `postgres`):

```
MEMBERS_DATABASE_URL=postgresql+psycopg://members_app:<pw>@127.0.0.1:5432/ekklesiaio-members-management
MEMBERS_MIGRATION_DATABASE_URL=postgresql+psycopg://postgres:<pw>@127.0.0.1:5432/ekklesiaio-members-management
```

(Keep the password-less/`127.0.0.1` form as before.) Then `uv run alembic upgrade head`. For tests,
make a scratch database (its name must contain `scratch` or `test`) owned by `postgres`, repeat the
GRANT / ALTER DEFAULT PRIVILEGES block in it, migrate it with the `postgres` URL, and point
`CARE_TEST_DATABASE_URL` at it with the `members_app` URL. To match prod exactly, create
`members_owner` (CREATE ROLE ... LOGIN; `ALTER DATABASE ... OWNER TO members_owner`; `REASSIGN OWNED BY
postgres TO members_owner` only on a scratch DB) instead of reusing `postgres`.

### Known limit: indexes under RLS

Under RLS, Postgres will not use the second column of an expression index such as
`uq_members_email_lower (church_id, lower(email))` for a `lower(email) = …` predicate, nor for `ILIKE`:
the policy's qual runs first, and `lower()` is not leakproof, so the planner won't push the user's
condition into the index. The `church_id` column is still used. Fine at today's sizes (one church has
hundreds of members); revisit (a leakproof wrapper function, or a plain `email` index) if a church grows
large.

### Review fixes (part 2)

- *What management-infra needs* rewritten: no infra change; the risk is an old task running after the
  RLS migration, so scale it to 0 before the migrate task.
- `b8d4e6a2c917` is frozen: the policy text and the 46 table names are written in the migration (down
  too), nothing imported from `data/rls.py` and nothing read from the database at run time.
- The coverage test asserts exactly one policy per tenant table, `PERMISSIVE`, `ALL`, with `qual` and
  `with_check` equal to the rendered expression (an extra `USING (true)` policy fails it, checked by
  hand), and that the no-RLS tables have none. `outbox_events` has its own not-filtered test.
- `do_orm_execute` syncs `app.church_id` before the column-load early return (a refresh of one column
  under another church's context is tested).
- Stale text fixed (this file's intro and heading, the `data/rls.py` test name, the
  `care_db_support.py` docstring: migrate with the owner URL, test with the app URL).
- From the bot review on PR #95: `_sync_rls_church` re-checks `session.info` after `session.connection()`
  (a new session no longer runs `set_config` twice, once from `after_begin` and once from the caller),
  and the worker (`worker/__main__.py`) logs the same `rls_bypass_reason` warning at startup as the API.

### Part 2 checks (scratch roles `mt_owner` / `mt_app`, database `mt-scratch-rls`)

See the commit messages and the report: the migration chain runs from an empty database as the
owner, `alembic check` is clean, `downgrade -1` / `upgrade head` round-trips, and the full suite
passes as `mt_app`.
