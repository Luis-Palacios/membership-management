# Prayer requests

Handoff spec for the membership-management side of **prayer requests**. Read the cross-repo spec
first: `../docs/specs/prayer-requests.md` (workspace folder `members-management/docs/specs/`); its
rules are referred to as *rule N*. This is Implementation order **step 2**: rules 1-21 and 23-28
(server side) and *Contracts > membership-management*. It builds on `docs/REPORT-TAGS-API-HANDOFF.md`
(items, segments, tags, the person timeline), `docs/CARE-API-HANDOFF.md` (visibility and *Others*
patterns, one access function), `docs/REPORT-AUTOSAVE-API-HANDOFF.md` (draft / submitted) and
`docs/PRAYER-FOLLOW-UP-API-HANDOFF.md` (the shared endpoint).

> **Parallel with auth-server**: it adds `prayerRequest: ['all', 'view', 'create', 'update']`
> (rule 28). This repo only reads the JWT's `perms`, so nothing here needs it deployed; tests build
> the claims by hand.
> **No email, no notifications, no new settings** (rule 29).
> **Deploy together with staff-app** (spec, *Deploy order*). The backfill runs in the migration.

Work through it **stage by stage**, one reviewable commit per stage, on `feature/prayer-requests`.
Each stage passes `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check` and the
tests (`uv run python -m unittest discover -s tests`; the DB tests need
`CARE_TEST_DATABASE_URL`, a scratch database migrated to head, see `tests/care_db_support.py`); the
migration stages also pass `uv run alembic check` and a `downgrade -1` / `upgrade head` round trip
on the scratch database.

Conventions kept: routes call services directly, `queries.py` builds `Select`s, schemas are
`CamelModel`, service errors are domain exceptions the router maps to HTTP errors, "today" is
`church_today()`, routes doing blocking database work stay plain `def`, every person reference is a
`member_id` **or** a `guest_id` (`PersonKey`), and `user_id` columns are JWT `sub` strings with no
foreign key.

## Progress (handoff log)

| Stage | Status | Commit |
| --- | --- | --- |
| 1. Tables, models, schema migration, `prayer_request_id` on report items | ✅ | `cc41638` |
| 2. Access function, add / read / edit / delete, list and counts | ✅ | `fbfd159` |
| 3. Status, updates, *Still praying*, the stream, the form's open list | ✅ | `27b78a2` |
| 4. Reports: link validation, sync on submit / edit / delete, `ReportItemSchema` | ✅ | `282aee9` |
| 5. Person timeline kind `prayerRequest` | ✅ | `348eca1` |
| 6. Backfill migration (8 church weeks) | pending | |
| 7. Seed, `docs/ARCHITECTURE.md`, `CLAUDE.md`, final checks | pending | |

## Layout

- `data/prayer/models/` (`prayer_request.py`, `prayer_request_person.py`, `prayer_request_update.py`),
  registered in `data/models.py`.
- `data/prayer/access_rules.py`: `PrayerViewer` (plain data, pure). `data/prayer/queries.py`:
  `prayer_visible_condition(viewer)` and `prayer_changeable_condition(viewer)`, **the** access
  function (rule 19): every route, list, count, report pill and timeline row uses it.
- `data/prayer/services.py` (writes), `lists.py` (list, counts, rows), `report_sync.py` (rules 5-10,
  called by `small_groups/services.py`; it imports models only, never `small_groups.services`),
  `errors.py`.
- `api/prayer_access.py` (builds the viewer from claims + member + led groups), `api/prayer_requests.py`
  (schemas from data), `api/routers/prayer_requests.py`, `api/schemas/prayer_requests.py`.

## Stage 1: tables, models, schema migration

- Models and one Alembic revision as in *Contracts > Migration* of the spec. Enums are VARCHAR +
  CHECK (`prayer_enum`, as `care_enum`). Checks: `visibility <> 'group' OR small_group_id IS NOT
  NULL`; the answer fields set exactly when `status = 'answered'`; `closed_note` only when `closed`;
  text 1-1024, others <= 200, answer 1-2000; `prayed` unique per request and `data->>'reportId'`
  (partial unique index).
- `small_group_report_items.prayer_request_id` (FK `prayer_requests` ON DELETE SET NULL, indexed,
  check: null on `followUp`).
- Tests: `alembic check`, `downgrade -1` / `upgrade head`, the DB checks refuse bad rows.

## Stage 2: access, CRUD, list, counts

- `PrayerViewer`: `user_id`, `member_id`, `sees_all` (`prayerRequest: all`), `can_view`,
  `can_update`, `led_group_ids` (the groups the caller's member leads or co-leads: the same helper
  as the small group scope, so a leader who steps down loses them on the next request).
  Visible: `all`; else `view` and (author, or `allLeaders`, or `group` with the group in
  `led_group_ids`). Changeable (rule 20): `update` and (`all`, author, or leads the group).
- `POST /prayer-requests` (`create`; 409 `link` without a member; 422 `visibility` for `group`
  with no group; the group must exist, be open and the caller must lead it or hold `all`, or 404/403
  as noted in *Decisions*), `GET /prayer-requests/{id}` (head without stream yet), `PATCH`, `DELETE`
  (rule 20), `GET /prayer-requests` (tabs, filters, **keyset cursor** paging, 25 per page) and
  `/counts`. Needs-an-update is a SQL condition (`status = 'praying'` and `last_activity_at` older
  than 56 church days, group open, changeable).
- Tests (DB): visibility matrix per role and visibility, 404 outside it, list/counts agree with the
  access function, cursor paging has no gaps or repeats, filters.

## Stage 3: status, updates, still praying, stream, open list

- `POST /prayer-requests/{id}/status`, `/prayed` (idempotent per report), `/updates`,
  `PATCH` / `DELETE /prayer-request-updates/{id}`, the stream on `GET /prayer-requests/{id}`
  (updates + events, newest first; `canEdit` own notes), `GET
  /small-groups/{id}/prayer-requests/open?reportId=`. Every write locks the request row, writes its
  event and bumps `last_activity_at` (never moved back).
- Tests: status transitions and 422 `answer` / `answered_on`, *Pray again*, note edit/delete only by
  its author, `prayed` once per report, the open list excludes this report's own requests and
  hides what the viewer can't see.

## Stage 4: reports

- `ReportItemInputSchema.prayerRequestId`, `ReportItemSchema.prayerRequest` / `prayerRequestId`
  (also on the shared endpoint). Rules 5-10 in `report_sync.py`: create as submitted and
  `submit_report` create the requests; `update_report` of a submitted report syncs (by id, then by
  exact text, then new; delete or unlink the rest); `delete_report` runs the same for every request;
  praise items validate the request belongs to the report's group (422 `prayer_request`).
- Tests: draft creates nothing, submit creates one per prayer item, edit keeps ids, an older client
  (no ids) makes no duplicates, removed untouched request is deleted, a touched one is unlinked with
  an event, deleting the report, foreign id 422, the pill only for viewers who can see the request,
  `prayerRequestId` only for editors.

## Stage 5: timeline

- Kind `prayerRequest` (`event: requested | answered`), counted in the `prayer` chip, report rows'
  prayer items carry the pill (rule 27).

## Stage 6: backfill

- Second revision: each prayer item of every submitted, held report with `meeting_date` in the 8
  church weeks before the deploy becomes a `praying` request (rule 11). Re-running creates nothing.

## Stage 7: seed and docs

- Seed a few requests, route table and section in `docs/ARCHITECTURE.md`, a line in `CLAUDE.md`.

### Decisions and deviations

(Filled in as the stages land.)
