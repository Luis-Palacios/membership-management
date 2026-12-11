# Multi-tenancy: membership-management changes

Handoff spec for the membership-management side of **multi-tenancy**. Read the cross-repo spec
first: `../docs/specs/multi-tenancy.md` (workspace folder `members-management/docs/specs/`). It
holds the rules (numbered below as *rule N*) and the contracts; this file is only what changes in
this API, and where the build deviates.

**What this repo does, part 1 (this branch):** the church becomes the tenant. A `churches` table
holds the settings that were environment variables; every table gets `church_id`; composite keys
make a cross-church reference impossible; the JWT's `church` claim sets a tenant context that the
ORM filters and fills; the worker runs church by church. **Part 2** (Row Level Security, the
`membership_app` database role) is a later session and is listed at the bottom, unticked.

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
| 4. Church-aware worker, notifications and auth-server calls | [x] | (this commit) |
| 5. Internal routes (`PUT /internal/churches/{id}`, accepted-invite) and the seed | [x] | (this commit) |
| 6. Docs | [ ] | |

Part 2 (a later session, **not started**):

| Stage | Status | Commit |
| --- | --- | --- |
| 7. `membership_app` role, grants, RLS and one policy per tenant table (migration 4) | [ ] | |
| 8. `set_config('app.church_id', …, true)` at the start of every transaction (API and worker) | [ ] | |
| 9. The coverage test (every table has `church_id`, RLS and its policy, or is on the non-RLS list), tests run as `membership_app` | [ ] | |
| 10. `MEMBERS_MIGRATION_DATABASE_URL` (Alembic and the migrate task use the owner), local init script, docs | [ ] | |

### Decisions and deviations

(Filled in as the stages land.)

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

## Part 2, for later sessions

Spec rules 26-28, *Contracts, Database roles*. Not touched in part 1, which only prepares for it:
every tenant table has `church_id`, raw SQL names it, and the worker already runs one church at a
time.
