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
  `GET /insights/my-activity`. Built on a second `feature/insights` branch after Part 1 was merged
  (PR #87) and staff-app had built on it (stages 5-7).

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
| 0. Handoff (this file) | ✅ | `2dcf4aa` |
| **Part 1, branch `feature/insights`** (spec rules 1-21, 33, 34) | | |
| 1. `data/insights/` queries: people of groups, touches, attendance window | ✅ | `d6057a4` |
| 2. Reasons, checked on and order (pure rules + service) | ✅ | `c309fe7` |
| 3. Router, schemas, errors, route table | ✅ | `ca82d01` |
| 4. Seed examples for any reason without one | ✅ | `d215e31` |
| Review fixes (Part 1): a role change is not a new join, DB tests for rule 2 and *Checked on*, one shared report window, follow-up tags only in the audience, notes | ✅ | `42e5a83` |
| PR #87 bot review: a same-day role change and back keeps the stay, a care log entry wins a same-date tie across groups, `checkedOn.kind` typed as the care log kind, a stale tests sentence | ✅ | `4b7e13d` |
| **Part 2** (spec rules 22-32), same branch name `feature/insights`, from `main` after Part 1's merge | | |
| 5. Leader activity: per-group reports, conversations, people reached | ✅ | `2de7684` |
| 6. Per-leader numbers, `GET /insights/leader-activity` | ✅ | `b55158b` |
| 7. `GET /insights/my-activity` | ✅ | `095d2f3` |
| Review fixes (Part 2): reuse `case_lists._overdue`, test that `groupId` narrows `leaders`, plans counted by `occurred_on` noted | ✅ | `2860a84` |
| PR #88 bot review: `conversationComments` counts only threads in the viewer's observation audience (rule 2), docs nits | ✅ | the commit "Address the PR #88 review" |
| Fix after the merge (branch `fix/insights-name-order`, found in staff-app's browser check): groups, leaders and people sort by name without accents (`data/text_order.py`), not by code point | ✅ | `4dedd5d` |
| PR #89 bot review: a group's `leaders` and a person's `groups` sorted the same way | ✅ | the commit "Address the PR #89 review" |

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

Part 1, built December 4, 2026. What was built follows the spec; where it chose or differs:

- **One window query instead of `missed_streaks_by_person`.** That helper is one query per group and only
  returns counts; the page also needs the date of the latest miss, the report it is on (for *Checked on*)
  and the `attended_church` rows, for every group at once. `attendance_window_query` is its all-groups form
  (same filter: held, submitted, newest 12, through tomorrow) and `rules.missed_run` is the same leading-run
  count. Checked against the helper on the full seed: the same people and counts.
- **`noChurch.sundays` is the length of the run** (at least 4), not always 4, so "the last {n} Sundays" stays
  true when it is longer. The window is 12 reports, which caps it.
- **`quiet` is `daysSinceTouch >= 60`** ("no touch in the last 60 days"); `new` is 7 <= days <= 30; "more
  than 30 days" for `quiet` is days > 30.
- **`lastAttended` is "since joining":** the newest attended meeting in the group on or after the current
  period's `joined_at`, else null.
- **Checked on, per row:** every reason of the row must be a missed-meeting or no-church one and each must
  have its own evidence; a row with `new` or `quiet` (even in another group) stays open. For `noChurch` the
  entry must be dated on or after the latest missed Sunday, and the observation is the one on the person's
  row of the newest report in the run. When both kinds of evidence exist the care log entry is shown.
- **`groups`** on an item are the groups that carry at least one of its reasons.
- **Two touches on one date:** the one shown as `lastTouch.kind` goes by `careLog`, `observation`, `tag`,
  `conversation`, `care`.
- **Visibility of touches:** observations and thread comments use `conversation_group_ids` (the observation
  audience the timeline and the care context use); tags use the small group scope; care log entries and
  cares use the care conditions. Two viewers can disagree about one person (rule 2): on the seed, an elder
  sees two guests as *quiet* less than the group's leader does, because the elder sees touches the leader
  can't.
- **A role change is not a new join (review fix).** `new`, `joinedAt`, the "since joining" cut of `lastAttended`
  and the 30-day `quiet` threshold use the start of the person's unbroken stay: periods in the same group
  are chained while one's `left_at` equals the next one's `joined_at` (`rules.unbroken_start`, one extra
  query, `closed_periods_query`). Leaving and coming back later is a new join.
- **Quiet boundary (decided):** `quiet` needs `today - lastTouch >= 60` days (`QUIET_DAYS`), so a touch exactly
  60 days ago no longer counts as recent; "more than 30 days in the group" is days > 30.
- **Follow-up tags (review fix):** a tag in a follow-up item is a touch only inside the observation audience
  (`conversation_group_ids`), as in the person timeline; prayer and praise tags count for any group in the
  small group scope (spec rule 2: the reports scope; the timeline shows them for any group, which for a
  scoped viewer I did not copy, so a leader never gets a touch from a group they don't lead).
- **One report window:** `latest_held_reports` in `data/small_groups/queries.py` is the single definition of
  reports rule 11's window (held, submitted, before a date, newest N per group, with a rank);
  `recent_attendance_marks_query` (so `missed_streaks_by_person`) and `attendance_window_query` both read it.
- **`care_log_entries.author_member_id` is NOT NULL** (`Mapped[int]`, always set: logging needs a linked
  member), so `care_evidence_query` keeps its inner join and `byName` is never null.
- **`groupId`:** 404 `group` when outside the caller's scope or unknown; a closed group in reach answers
  empty.
- **Query shape:** the care conditions have their own subqueries over the entry's people and members, so the
  touch and evidence queries read those tables **under an alias** (SQLAlchemy otherwise auto-correlates the
  subqueries away: "returned no FROM clauses").
- **Seed:** the existing seed already produced `missedMeetings` (guest group), `new` (guest groups), `quiet`
  and an observation-based *Checked on*, but nothing for `noChurch`, a care-log *Checked on*, or any example
  in a member group for a leader. `seed/insights.py` adds five members to the first member group with a
  meeting day (no random numbers, last seeder): Yessenia (`new`), Lourdes (`quiet`), Marta (`noChurch`),
  Omar (`missedMeetings`, open) and Julio (`missedMeetings`, checked on by a call). The local dev database
  was **not** reseeded; the seeder was tried on a scratch database (`members_scratch_insights`, created,
  migrated and seeded for this, `--reset` run there only).
- **Tests:** `tests/test_insights_rules.py` (pure rules, no database) and `tests/test_insights_db.py` (on the
  `CARE_TEST_DATABASE_URL` harness: an elders-only entry is no touch for the leader but is for the elder, a
  shared entry is for both, *Checked on* by a done call for the leader and not by an elders-only one, a
  co-leader set back to member is not `new`, leaving and returning is). The routes were tried with
  `TestClient` and overridden claims against the local database (read only) and the scratch database, as
  admin/elder (unlinked and linked), a leader of a member group, a co-leader, a leader of a guest group, a
  leader leading nothing, an unlinked leader, a role without small group access (403) and out-of-reach and
  unknown `groupId` (404).
- **Timing** (elder, full seed, `TestClient`): about 450 ms for the first request of a process (connection and
  statement warm-up), 45-55 ms after; a leader 45-95 ms.

### For the other repos

- **staff-app:** regenerate the API types. The response is `{ today, items, openCount, checkedCount }`;
  an item is `{ person { kind, id, name, canOpen }, groups [{ id, name }], reasons, lastTouch, checkedOn }`.
  `reasons[]` is a union on `kind`: `missedMeetings { groupId, count, lastAttended | null, latestMissed }`,
  `noChurch { groupId, sundays }`, `new { groupId, joinedAt }`, `quiet { groupId, daysSinceTouch | null }`.
  `lastTouch` is `{ date, kind }` or null (`observation | careLog | tag | conversation | care`).
  `checkedOn` is null, `{ via: "careLog", entryId, date, kind, byName }` or `{ via: "observation",
  reportId, date }`. Errors: 403 (no small group access), 404 with `group` in `detail`. Open items come first,
  then the checked-on ones; `openCount` / `checkedCount` count each part, and the block takes the first 3 open
  items.
- **auth-server:** nothing.

## Part 2: leader activity

`GET /insights/leader-activity?weeks=&groupId=` (`smallGroups: all`) and `GET /insights/my-activity?weeks=`
(scoped; 403 for `smallGroups: all` and for no small group access, 409 `member` without a linked member, 422
`weeks` outside 4, 8, 12, 26). Code: `data/insights/activity_queries.py`, `activity_rules.py` (pure),
`activity_results.py`, `activity_services.py`; schemas `ActivitySchema` and friends in `api/schemas/insights.py`;
routes in `api/routers/insights.py`. Tests: `tests/test_insights_activity_rules.py` (pure) and
`tests/test_insights_activity_db.py` (DB-backed, including the routes through `TestClient`).

### Decisions and deviations (Part 2, built December 4, 2026)

- **The reports window is `recent_meetings`**, the function behind reports rule 10 and the groups dashboard, called
  with the period's first and last day instead of the fixed 28 days (it already took any `start`/`end`). A meeting is
  *filed* when a submitted report exists in its church week (a held one beats a no meeting), as in rule 10.
- **Church-wide no meeting** is left out of `expected` in two cases: the meeting's report is still linked
  (`no_meeting_week_id` not null), or the meeting has no report in a week the church marked (a group created or given
  a meeting day afterwards). A leader's own edit unlinks the report, so it then counts as `notHeld`.
- **Days to submit** uses the report's own `meeting_date` (not the candidate Tuesday): the church date of
  `submitted_at` minus it, never below 0, for filed and not-held reports alike. `medianDaysToSubmit` is a float (a
  median of two values can be 1.5); the share is rounded to 2 decimals, the per-report averages and median hours to 1.
- **Conversations:** every non-deleted elder-side comment written in the period on a thread of the group's reports is
  one wait; its reply is the first non-deleted leaders-side comment in the same thread **after** it (any leader, any
  time, even after the period). `unanswered` counts the elder comments with none. A leaders-side comment before the
  elder one is not a reply. `side` is the stored column (`comment_side` at write time).
- **People reached** reuses Part 1's `touches_query`, which gained a `between` bound on every branch (a touch dated
  inside the period, both ends included). The roster is Part 1's `people_of_groups_query` (leaders excluded, the
  viewer's own member excluded), so for my-activity it is what the caller can see; an elders-only entry does not
  count for a leader (tested through the route).
- **Visibility for non-elder callers:** conversation numbers are computed only for groups in the caller's observation
  audience (`conversation_group_ids`; otherwise 0 and null); `observationsPerReport` is null for a group outside it.
  `itemsPerReport` counts every item (prayer, praise and follow-up together, as the spec says).
- **Per leader:** `wrote` = done entries they authored with `occurred_on` in the period (a completed plan included);
  `tookPart` = done entries in the period they are named on in "with whom" (care rule 3), whoever wrote them; `plans`
  are the **author's** plans dated in the period: `done` (status done with `completed_at` set), `cancelled`, and
  `pastDue` (still planned: the period ends yesterday, so a planned entry in it is always past due). "Dated" is
  `occurred_on`, and completing a plan sets it to the day it really happened (`data/care/services.py`): there is no
  planned-date column. So a plan made for Nov 20 and done on Dec 4 counts on Dec 4 (outside an 8-week period ending
  Dec 3, in neither `done` nor `pastDue`), and a plan for Oct 1 done on Oct 12 counts as done in a period starting
  Oct 9. Accepted (review): counting by planned date needs a migration and a column; noted for later. Entries and cares
  go through the viewer's visibility conditions (`care_log_visible_condition`, `care_visible_condition`), so an elder
  sees all and a leader sees what the care rules let them.
- **Cares:** owned today through `care_case_owners.member_id`, status open or monitoring; overdue is
  `case_lists._overdue` (care rule 23: `next_check_in_on < today`), reused rather than copied.
- **Groups:** every open group (a group with no leader today is listed with `leaders: []`); `groupId` of an unknown or
  closed group is 404 `group`. For my-activity the groups are the open groups the caller leads or co-leads today, and
  the caller is the only leader listed in them and in `leaders`. A scoped caller leading nothing gets empty lists.
- **Query count** (elder): groups, leaders, report window (`recent_meetings`: report dates, leadership), report stats,
  church-wide weeks, elder comments, roster, touches, then four for the leaders: about 14 queries plus the care
  context's, none per group or person.
- **Timing** (elder, full dev seed, 7 groups and 13 leaders, `TestClient`, read only): first request of a process about
  360 ms (warm-up), then 52-61 ms at 8 and at 26 weeks; a leader's my-activity at 26 weeks 59-67 ms.
- **Tests:** pure rules (median, share within 2 days, church-wide week, notes per report, reply hours, unanswered); DB:
  expected/filed/notHeld/notFiled with a church-wide no-meeting week, period boundaries, a meeting without a leader
  that day, reply hours with deleted and out-of-period comments, people reached for an elder vs a leader, leaders
  (co-leader, former leader, closed group), care log wrote / tookPart / plans, conversation comments, cares owned and
  overdue, and the routes (shape, `weeks` 422, `groupId` 404, 403 for a leader and for no permissions on the elder
  route, my-activity for a leader and a deacon, 403 for the elder, 409 unlinked, empty for a leader of nothing).

### For the other repos (Part 2)

- **staff-app:** regenerate the API types. Both routes return `{ from, to, weeks, groups, leaders }`. A group is
  `{ smallGroup { id, name }, leaders [{ memberId, name, role: "leader" | "co_leader" }], reports { expected, filed,
  notHeld, notFiled, medianDaysToSubmit | null, submittedWithin2DaysShare | null, observationsPerReport | null,
  itemsPerReport | null }, conversations { medianReplyHours | null, unanswered }, peopleReached { reached, roster } }`;
  a leader is `{ member { id, name }, groupIds, careLog { wrote, tookPart, plans { done, cancelled, pastDue } },
  conversationComments, cares { owned, overdue } }`. Errors: 403 (no permission, or a full role on my-activity), 404
  `group` (leader-activity only), 409 `member` (my-activity without a linked member), 422 `weeks`. `weeks` defaults to
  8 when absent; any other value than 4, 8, 12, 26 is 422, not a silent fallback, so the page should validate before
  calling.
- **auth-server:** nothing.
