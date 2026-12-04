# Insights: people to check on, and leader activity

Handoff spec for the membership-management side of **insights**. Read the cross-repo spec first:
`../docs/specs/insights.md` (workspace folder `members-management/docs/specs/`). Its rules are
referred to as *rule N*; rules of other specs are named (*reports rule 11*, *care rule 8*,
*conversations rule 23*, ...).

What this adds:

- **Part 1, people to check on** (rules 1-21, 33, 34): `GET /insights/people-to-check-on`, who is
  slipping away: missed meetings, no church, new and not yet noted, quiet. Read-only, computed on
  read, no migration.
- **Part 2, leader activity** (rules 22-32): `GET /insights/leader-activity` and
  `GET /insights/my-activity`. **Not started, later branch** (same branch name `feature/insights`
  in the spec, but it ships after Part 1 is merged and staff-app has built on it).

Branch **`feature/insights`**, one reviewable commit per stage.

- **Checks.** Each stage must pass `uv run ruff check .`, `uv run ty check` and
  `uv run python -m unittest discover -s tests`.
- **Roles to try** (`TestClient` with the claims dependency overridden, as earlier handoffs did,
  against the local DB, read only):
  - `admin` / `elder`: `smallGroups: all`
  - `smallGroupLeader` leading a member group, one leading a guest group, one leading nothing
  - a role without small group access (403)
  - `groupId` outside reach (404 `group`)
- **Don't reseed or reset the dev database.** This feature writes nothing.

Keep the existing conventions: routes call `services.py` directly, `queries.py` builds `Select`s,
`results.py` holds the result types, schemas are `CamelModel`, "today" is `church_today()`, blocking
routes stay plain `def`, and every route names its permission.

## Progress (handoff log)

| Stage | Status | Commit |
| --- | --- | --- |
| 0. Handoff (this file) | ✅ | the commit "Add the insights API handoff" |
| **Part 1, branch `feature/insights`** (spec rules 1-21, 33, 34) | | |
| 1. `data/insights/` queries: people of groups, touches, attendance window | ✅ | `d6057a4` |
| 2. Reasons, checked on and order (pure rules + service) | ✅ | the commit "Add the insights reasons, checked on and order" |
| 3. Router, schemas, errors, route table | ⬜ | |
| 4. Seed examples for any reason without one | ⬜ | |
| **Part 2, later branch** (spec rules 22-32) | | |
| 5. Leader activity: per-group reports, conversations, people reached | not started | |
| 6. Per-leader numbers, `GET /insights/leader-activity` | not started | |
| 7. `GET /insights/my-activity` | not started | |

## Part 1

### Stage 1: queries (`data/insights/queries.py`)

Everything is **set-based over the groups in scope**: one query per kind of data, never per person
or per group (rule 34).

- **People of the groups** (rule 3): `small_group_members` rows with `left_at` null, role `member`
  (leaders and co-leaders of a group are never listed for it), in an **open** group, whose member or
  guest is `active`, minus the viewer's own member. The scope is `SmallGroupScope`
  (`smallGroups: all` = every open group; otherwise the groups the caller leads). A person in
  several groups gives several rows; the service merges them into one item.
- **Attendance window:** per group, the latest `MISSED_STREAK_REPORT_WINDOW` (12) held, submitted
  reports with `meeting_date < tomorrow` (so today's counts), in **one** query with a window
  function (`row_number() over (partition by group)`), with each person's `attended_group`,
  `attended_church` and whether the row has an observation. Same filter as
  `recent_attendance_marks_query` (the per-group one `missed_streaks_by_person` uses); this is its
  all-groups form (see *Decisions*).
- **Touches** (rule 1), one `UNION ALL` of five sources reduced to the newest date per person and
  kind, each already limited to what the viewer can see (rule 2):
  - observation on an attendance row of a held, submitted report: the report's group in the
    viewer's observation audience (`conversation_group_ids`, the same one the person timeline and
    the care context use); date = meeting date;
  - done, not deleted care log entry about the person: `care_log_visible_condition(viewer)`; date =
    `occurred_on`;
  - tag in a report item of a held, submitted report: the report's group in the small group scope;
    date = meeting date;
  - non-deleted comment in a report conversation about the person: group in the observation
    audience; date = the comment's church date (`timezone(tz, created_at)::date`);
  - activity on a care the person is one of the people of: `care_visible_condition(viewer)`; date =
    `last_activity_at` as a church date.
- **Last attended** per (group, person), only for people on a missed streak.
- **Care log evidence** for *Checked on*: done, not deleted, visible entries about the people with
  a checkable reason, with id, date, kind and author name.

### Stage 2: reasons, checked on, order (`data/insights/rules.py`, `services.py`)

- `rules.py` is **pure** (no DB): the constants (`MISSED_MEETINGS_MIN = 3`, `NO_CHURCH_SUNDAYS = 4`,
  `NEW_IN_GROUP_DAYS = 30`, `NEW_GRACE_DAYS = 7`, `QUIET_DAYS = 60`), the missed run, the no-church
  run (deduplicated by `church_sunday`, `attended_church` null neither breaks nor extends), and the
  four reasons for one person in one group (rules 5-8). Unit-tested without a database.
- `services.people_to_check_on(...)`: runs the queries, builds the reasons per person and group,
  puts them in rule 9's order, decides *Checked on* (rule 10), orders (rule 15) and counts.

### Stage 3: route (`api/routers/insights.py`, `api/schemas/insights.py`)

`GET /insights/people-to-check-on?groupId=`, `smallGroups: view` (the scope dependency gives 403
without it). Builds the caller as the care routes do (`CareContextDep`: care log viewer, observation
audience), adds `person.canOpen` from `viewable_people` (tags rule 12), and maps the result to the
contract. `groupId` outside reach or not existing: 404 `group`. Registers the router in
`api/main.py` and adds the route to `docs/ARCHITECTURE.md`.

### Stage 4: seed

Check what the seed produces per reason on the local DB; add the minimum (a member who joined 10
days ago, a quiet member) in `data/seed/` only where a reason has no example.

## Decisions and deviations

*(Filled in as the stages land.)*
