# Group member order (membership-management)

Handoff for the API and data layer of **Group member order** (`../docs/specs/group-member-order.md`): per-group custom roster ordering (`small_group_roster_positions`), shared ordering across the group page, report form and saved reports, cleanup on leaving paths, and `PUT /small-groups/{small_group_id}/roster-order`.

- Rules and contracts: `../docs/specs/group-member-order.md` (Rules 1–12, *Contracts → membership-management*).
- `staff-app` (`../staff-app/docs/design/GROUP-MEMBER-ORDER.md`) starts after this branch is reviewed and regenerates API types. `auth-server` has no change.

Branch **`feature/group-member-order`**. Each stage: `uv run ruff check .`, `uv run ty check`, `uv run python -m unittest discover -s tests`, `uv run alembic check`.

## Progress (handoff log)

| Stage | Status | Commit |
| --- | --- | --- |
| Handoff written | ✅ | `6487313` |
| 1. Migration & model (`small_group_roster_positions`) | ✅ | `8a496da` |
| 2. Ordering (`_roster_order`, `roster_on_date`, `build_report_detail`, `_detail`) & leaving-path cleanup | ✅ | `cbec21b` |
| 3. `PUT /small-groups/{small_group_id}/roster-order` route, schemas & service | ✅ | `5989859` |
| 4. Automated tests & final verification | ✅ | `06aea6a` |

## Plan per stage

1. **Migration & model.**
   - `SmallGroupRosterPosition` (`small_group_roster_positions`) in `data/small_groups/models/small_group_roster_position.py`, exported from `data/small_groups/models/__init__.py` (registered via `data/models.py`):
     - `id` identity PK; `small_group_id` FK `small_groups.id` (indexed); `member_id` FK `members.id` nullable (indexed); `guest_id` FK `guests.id` nullable (indexed); `position` int not null.
     - `CheckConstraint("num_nonnulls(member_id, guest_id) = 1", name="one_person")`.
     - Partial unique indexes: `(small_group_id, member_id)` where `member_id IS NOT NULL`, and `(small_group_id, guest_id)` where `guest_id IS NOT NULL`.
   - Generate and review Alembic migration, verify `alembic check` and `upgrade head` / `downgrade -1` / `upgrade head` round-trip. No rows at start (rule 2).
2. **Ordering & leaving paths.**
   - `get_roster_positions(session, small_group_id) -> dict[PersonKey, int]` and shared sort key in `data/small_groups/services.py`: position first (people without one after, rule 3), then default `_roster_order` (`role`, `guest_id is not None`, `name`, `id`).
   - Apply in `roster_on_date` (report form), `build_report_detail` (drafts and saved reports, rule 7–8), and `_detail` in `api/routers/small_groups.py` (group page — guests no longer always after members).
   - One helper `delete_roster_position` (and `delete_roster_positions_for_member` for bulk member deactivation) called in the same transaction from every leaving path (rule 4):
     - `remove_small_group_member` (`data/small_groups/services.py`)
     - `remove_guest_from_group` (`data/small_groups/services.py`)
     - `_check_guest_can_join` move branch (`data/small_groups/services.py`)
     - `deactivate_member` (`data/members/services.py`, only for groups whose open period was closed, preserving closed groups per rule 6)
     - `deactivate_guest` (`data/guests/services.py`)
   - Do **not** delete positions on role changes (rule 5) or `close_small_group` (rule 6).
3. **`PUT /small-groups/{small_group_id}/roster-order` route, schemas & service.**
   - Schemas in `api/schemas/small_groups.py`: `RosterPersonRefSchema` (`type: Literal["member", "guest"]`, `id: int`), `SmallGroupRosterOrderSchema` (`people: list[RosterPersonRefSchema]`).
   - Service `set_small_group_roster_order(session, small_group, people)` in `data/small_groups/services.py`: locks `small_group` row, checks `closed_at` (`SmallGroupClosedError` → 409 `"This small group is closed."`), verifies `people` is an exact, duplicate-free match for the group's active members and guests (`RosterChangedError` → 409 `CodedHTTPError(409, "The group's people changed.", "roster_changed")`), replaces all positions for the group with 0-based dense positions in one transaction.
   - Route `PUT /small-groups/{small_group_id}/roster-order` in `api/routers/small_groups.py`: `require_permission("smallGroups", "update")`, `SmallGroupScopeDep` (`_get_or_404`), `rate_limit("30/minute", scope="update_small_group_roster_order")`, returns `SmallGroupDetailSchema` in the new order.
4. **Automated tests & final verification.**
   - Unit and DB-backed tests in `tests/test_group_member_order.py` covering default order, custom order with interleaved roles/guests, people without positions after positioned ones, all 5 leaving paths, role change & close group preservation, past report ordering, and `PUT /roster-order` auth/scope/409s/atomic replace.
   - Run `ruff check .`, `ty check`, `alembic check`, and `unittest discover -s tests` (both unit and DB tests).

## Decisions and deviations

- Added `CheckConstraint("position >= 0", name="non_negative_position")` on `small_group_roster_positions` to enforce 0-based positions at the DB level.
- Extracted `data/small_groups/roster_positions.py` so `small_groups`, `members`, and `guests` services share `get_roster_positions`, `roster_sort_key`, and delete helpers without circular imports.
- PR #92 review note: `build_report_detail` fetches `positions` once and passes it to `roster_on_date(..., positions=positions)` to avoid a duplicate query.
