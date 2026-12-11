# Remove the legacy SQL Server DB

Handoff spec for the membership-management side of **removing the legacy SQL Server DB**
(`assimilation`). Read the cross-repo spec first: `../docs/specs/remove-legacy-db.md` (workspace
folder `members-management/docs/specs/`); its rules are referred to as *rule N*. This is
Implementation order **step 2**: rules 1-5 and *Contracts > membership-management*.

> **Parallel with staff-app and auth-server.** The contract is "these routes and this permission stop
> existing"; nothing new is added, so nothing here needs another repo first. Deploy order (spec):
> staff-app, then this API, then auth-server.
> **No Alembic migration** (rule 4). `members.legacy_id` and `guests.legacy_id` stay (rule 3).

Work through it **stage by stage**, one reviewable commit per stage, on `feature/remove-legacy-db`.
Each stage passes `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check` and the
tests (`uv run python -m unittest discover -s tests`; the DB tests need `CARE_TEST_DATABASE_URL`).

## Progress (handoff log)

| Stage | Status | Commit |
| --- | --- | --- |
| 1. Remove the `applications` and `people` routers and schemas, the CLI, `SessionDep`; health reports only Postgres | ✅ | `e436a2b` |
| 2. Remove `data/assimilation/`, `ASSIMILATION_*` settings, `pyodbc`, the ODBC driver in the `Dockerfile` | ✅ | `d7102a2` |
| 3. Tests and docs (rule 5) | ✅ | `ee467e7` |

## Contract

- `GET /applications`, `GET /applications/{id}`, `POST /applications/approve`,
  `POST /applications/reject`, `GET /people/{person_id}/events` and
  `GET /people/{person_id}/first-assistance` return **404**.
- `GET /health` lists only `members` under `databases`.
- `get_assimilation_db` and `SessionDep` in `api/dependencies.py` are gone (`MembersSessionDep` stays).
- The `membershipApplications` permission is no longer checked anywhere here.

## Stage 1: routers, schemas, CLI, dependencies, health

- Delete `api/routers/applications.py`, `api/routers/people.py`, `api/schemas/applications.py`,
  `api/schemas/people.py`; unregister them in `api/main.py`.
- Delete the `cli/` package (its only command read applications from the legacy DB). The
  `membership-management` console script points at `membership_management:main` (a placeholder), so
  it stays.
- `api/dependencies.py`: drop `get_assimilation_db` and `SessionDep`.
- `api/main.py` and `api/logging_config.py`: take `settings` (`debug`, `environment`) from
  `data/config.py` (members DB), drop the `assimilation` engine, its `dispose()` and its health entry.

## Stage 2: the data package, settings, driver

- Delete `data/assimilation/` (models, config, database).
- `ASSIMILATION_*` disappears from `.env.example` (`.env` is not edited here). Nothing else read it.
- `pyproject.toml`: remove `pyodbc`; refresh `uv.lock`.
- `Dockerfile`: remove Microsoft's apt repo and key, `msodbcsql18`, unixODBC and anything only they
  needed.

## Stage 3: tests and docs

- Tests for the removed routes: none existed (`tests/test_care_log_range.py` only matched the word
  "people"). No health test pattern exists, so none was added; the six routes were checked to be 404
  with a `TestClient`.
- `docs/ARCHITECTURE.md`, `README.md`, `CLAUDE.md`, `AGENTS.md`, `GEMINI.md` (if they mention it),
  `docs/ROADMAP.md`, `.github/copilot-instructions.md`, `.claude/skills/db/SKILL.md`: remove the
  legacy DB sections. Old `*-HANDOFF.md` files are history and stay as they are.

## Deviations

- `uv run ruff format --check .` fails on three files that this branch does not touch
  (`worker/events.py`, `tests/test_care_sharing.py`, `tests/test_group_member_order.py`); the same on
  `main`. Left alone.
- `members.legacy_id` / `guests.legacy_id` comments reworded (they said "temporary while we migrate" /
  "points to the assimilation DB"); columns untouched.
- `.env` (local, untracked) still has `ASSIMILATION_*`; it is ignored (`extra="ignore"`), delete the
  lines by hand.
- Review fixes (spec review): the OpenAPI `description` in `api/main.py` no longer lists membership
  applications; the `/health` comment talks about one DB; `README.md` (seed paragraph) and
  `CLAUDE.md` (`lifespan` disposes only the members engine) no longer mention the legacy DB.
