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
| 4. Church-aware worker, notifications and auth-server calls | [x] | cfaacde |
| 5. Internal routes (`PUT /internal/churches/{id}`, accepted-invite) and the seed | [x] | 2ba7f4c |
| 6. Docs | [x] | f70d5c8 |

Part 2 (a later session, **not started**):

| Stage | Status | Commit |
| --- | --- | --- |
| 7. `membership_app` role, grants, RLS and one policy per tenant table (migration 4) | [ ] | |
| 8. `set_config('app.church_id', …, true)` at the start of every transaction (API and worker) | [ ] | |
| 9. The coverage test (every table has `church_id`, RLS and its policy, or is on the non-RLS list), tests run as `membership_app` | [ ] | |
| 10. `MEMBERS_MIGRATION_DATABASE_URL` (Alembic and the migrate task use the owner), local init script, docs | [ ] | |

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

## Part 2, for later sessions

Notes from the part 1 review (stages 8-10):

- Set `app.church_id` in a session `after_begin` hook, from the context variable, not once at the
  start of the request: the tenant dependency reads `churches` first, and some routes commit
  mid-request (e.g. `link_member_by_accepted_invite`), which starts a new transaction.
- The `a7d3c5e1f942` backfill test and the `data/seed/__main__.py` table counts will need a church
  set while running as `membership_app`.
- An uncorrelated `exists()` isn't covered by the ORM criteria; RLS covers it.
- The composite many-to-one relationships from `tenant_keys.py` would null `church_id` if one is set
  to `None` in the ORM. Nothing does today; keep it that way.

Spec rules 26-28, *Contracts, Database roles*. Not touched in part 1, which only prepares for it:
every tenant table has `church_id`, raw SQL names it, and the worker already runs one church at a
time.
