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
| 6. Backfill migration (8 church weeks) | ✅ | `56edce2` |
| 7. Seed, `docs/ARCHITECTURE.md`, `CLAUDE.md`, final checks | ✅ | `c8501ad` |
| Review fixes (see *Review fixes* below) | ✅ | `2655da8` |
| PR review fixes (see *PR review fixes (#93)* below) | ✅ | `d0e4379` |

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

No rule of the spec was reopened. What the spec left open, and what differs from it:

- **Paging (rule 24).** The repo had no cursor paging, so `GET /prayer-requests` pages by keyset
  (`nextCursor`, 25 a page) on the tab's sort (`last_activity_at`, or `answered_on` for *Answered*) plus
  `id` as the tie-break; a bad cursor is 422 `cursor`. Tests cover gaps, repeats and ties.
- **"Untouched" (rule 9)** is: still `praying`, `group` visibility, no Others, and no update other than
  `created`. A *Still praying* (`prayed`), a note, a status change and a visibility change each count.
- **Drafts and links.** A draft carrying a `prayerRequestId` on a prayer item is 422 `prayer_request`
  (a draft has no requests to link); a praise item's link is checked on drafts too (it only needs the
  group's request).
- **Author without an account.** `author_user_id` is `""` when the submitting member has no `user_id`
  (the column is NOT NULL, the member id is the real author); the backfill does the same.
- **Who writes the sync.** The author of a new request is whoever submitted the report (rule 5), also
  when someone else edits it; the editor (or the deleting caller) is only the actor named on the
  `created` and `unlinked` events.
- **`prayerRequestId` echo (rule 21).** Sent back only when the caller has `smallGroupReports: update`
  and the group is open; the shared endpoint never sends it. `prayerRequest` (the pill) goes to anyone
  who can open the request.
- **Timeline (rule 27).** Picking a group keeps that group's requests (church requests are hidden then,
  as for the care sources); the `groups` list is still built from reports only. Order on one date:
  status, care log, care, prayer request, reports.
- **Backfill window (rule 11).** "8 church weeks before the deploy" is the current, partial church week
  plus the 8 full weeks before it: from the Sunday 8 weeks before the current week's Sunday, through
  today (church date, `CHURCH_TIMEZONE` read from the environment, default Managua). An item whose report
  has neither `submitted_by_member_id` nor `started_by_member_id` is skipped (no author to give).
  `downgrade()` does nothing (the previous downgrade drops the tables).
- **Praise link check vs rule 19.** A praise item's `prayerRequestId` is checked against the report's
  group only, not against what the caller may open. Deliberate: a re-save of a report keeps working after
  the request went private, and the check reveals only that an id exists in the leader's own group.
- **Create into an unreachable group.** `POST /prayer-requests` answers 404 "Small group not found." for a
  group the caller can't add requests for (as for a group that doesn't exist).
- **Plumbing.** `tagged_person_rows` (small_groups services) and `segment_inputs` (`api/report_items.py`)
  were made public, `set_people` / `tagged_by` live in `data/prayer/people.py` (so `report_sync.py` never
  imports `prayer.services`), and `PrayerRequestRefSchema` is in `api/schemas/prayer_ref.py` to avoid an
  import cycle between the report and prayer schemas.
- **Not mine, seen on the way.** `uv run ruff format --check .` already failed for four files before this
  branch; `uv run alembic heads` raises `NameError` on `op.f` in `ecbadacc8044` (`upgrade`, `check` and
  `downgrade` work). Stages 1 to 3 are co-authored `Claude Opus 5.5`, 4 onwards `Claude Sonnet 5.5`, as the
  attribution instruction changed.

### Review fixes

From the spec review of the branch (one commit, `2655da8`):

1. **Sync race (rule 9).** Both reads of a report's requests in `report_sync.py` (`_locked_owned`, used by
   the edit sync and the report delete) are `FOR UPDATE` and re-read the rows, so a note, *Still praying*
   or status change in flight (they lock the request first) finishes before "untouched" is decided.
2. **Status transitions (rule 12).** Only `praying` goes to `answered` or `closed`; from `answered` or
   `closed`, answered / closed again is 409 `status` ("Pray again first: only a request still being
   prayed for can be marked answered or no longer needed."). Tests for each refused transition.
3. **N+1.** The open list and the timeline's prayer source eager-load `small_group`, `author` and
   `source_report`. No query-count test: the repo has no pattern for one.
4. **Meeting date (rule 5).** The sync sets `requested_on` to the report's meeting date on every matched
   request. An answered request whose `answered_on` is before the new date keeps its `requested_on`, so
   `answered_on >= requested_on` holds.
5. **Author on edit.** See *Who writes the sync* above.
6. **Search (rule 24).** `search_condition` removes the `@{member:id}` / `@{guest:id}` tokens in SQL
   (`regexp_replace`) before matching the text; tagged names still match as before.
7. **Decisions only:** the praise-link check, the backfill window and the create 404, recorded above.

### PR review fixes (#93)

From the bot review of the PR (commit in the progress log's *PR review fixes* row):

1. **Leader makes a group request Elders only.** Rule 18 lets any leader of its group change visibility,
   so the change stays allowed (decided by the user over the bot's "author or `all` only"). It used to
   commit and then answer 404, because the caller no longer sees it; now the PATCH answers 200 with the
   saved request, `canChange` and `canDelete` false, and later reads are 404. staff-app then leaves the
   request's page with a note that only elders can see it now.
2. **`canDelete` needs `prayerRequest: update`,** as the DELETE route does, so a view-only caller is never
   offered a delete that 403s.
3. **Cursor id bounds.** A cursor whose id isn't a JSON integer in Postgres `integer` range (a boolean,
   0, past 2^31−1, a string) is 422 `cursor` instead of a 500.
4. Removed the unused `MAX_RANGE_DAYS` from `data/prayer/lists.py` (the *Answered* range is checked by
   `timeline_services.resolve_range`).
