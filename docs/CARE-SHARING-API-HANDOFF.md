# Care sharing with the elders, Part 1 (membership-management)

Handoff for the API and worker side of **Share with the elders** (Part 1 of `docs/specs/care-sharing.md`): sharing done care log entries with every elder/admin (`careLog: all`), tracking **Seen by**, and sending in-app, email, and push notifications via the outbox worker.

- Rules and contracts: `../docs/specs/care-sharing.md` (*rule N*, Part 1: Rules 1–15, Rule 29, *Contracts → membership-management*).
- Built in parallel with auth-server (`../auth-server/docs/CARE-SHARING-HANDOFF.md`); the contract between them (`care-log.shared`, `data`, `path`) is fixed by the spec. staff-app (`../staff-app/docs/design/CARE-SHARING.md`) starts after this branch is reviewed and regenerates API types.

Branch **`feature/care-sharing`**. Each stage: `uv run ruff check .`, `uv run ty check`, `uv run python -m unittest discover -s tests`, `uv run alembic check`.

## Progress (handoff log)

| Stage | Status | Commit |
| --- | --- | --- |
| Handoff written | ✅ | `0574e28` |
| 1. Migration & models (`care_log_entry_shares`, `care_log_entry_share_recipients`, `report_care_drafts.share_with_elders`) | ✅ | `0fab56c` |
| 2. Flag `CARE_LOG_SHARE_NOTIFICATIONS_ENABLED`, token check, `.env.example`, `GET /me` `features.careLogSharing` | ✅ | `e9515d2` |
| 3. Sharing service, routes (`/share`, `/seen`, `shareWithElders` on create/complete/report drafts), `CareLogEntrySchema` (`share`, `canShare`) | ✅ | `f6f30f8` |
| 4. Outbox event `care_log_entry.shared`, consumer, and worker integration | ✅ | `16fd6c3` |
| 5. Notification preferences (`careLogShare` in `email`, `available`, `push`, `availablePush`) | ✅ | `501dceb` |
| 6. Automated tests & final verification | ✅ | `58c6b49` |
| 7. PR #90 review fixes | ✅ | *(this commit)* |

## Plan per stage

1. **Migration & models.**
   - `CareLogEntryShare` (`care_log_entry_shares`): `id`, `care_log_entry_id` (unique FK `care_log_entries.id` cascade), `shared_by_user_id`, `shared_by_member_id` (FK `members.id`), `created_at`, `recipients_resolved_at` (nullable).
   - `CareLogEntryShareRecipient` (`care_log_entry_share_recipients`): `share_id` (FK `care_log_entry_shares.id` cascade, PK), `user_id` (PK), `member_id` (FK `members.id`), `seen_at` (nullable).
   - `ReportCareDraft` (`report_care_drafts`): `share_with_elders` (`Boolean`, `not null`, `server_default=false()`).
   - Register in `data/care/models/__init__.py`. Generate and review Alembic migration, verify `alembic check` and `upgrade`/`downgrade` round-trip.
2. **Flag & `/me` feature.**
   - `NotificationSettings.care_log_share_notifications_enabled` (`CARE_LOG_SHARE_NOTIFICATIONS_ENABLED`, default `False`). Requires `INTERNAL_API_TOKEN` when enabled; included in `any_emails_enabled` so the worker runs.
   - `.env.example` entry for `CARE_LOG_SHARE_NOTIFICATIONS_ENABLED=False`.
   - `GET /me` `MeFeaturesSchema` gains `care_log_sharing: bool` (`careLogSharing`) so `staff-app` knows whether to show the *Let the elders know* checkbox on the log form and report draft form.
3. **Sharing service, routes & schemas.**
   - `POST /care-log/{id}/share` (`careLog: create`) → 201 `CareLogShareSchema`. Errors: 404 outside audience or deleted, 404 `sharing_disabled` when flag off, 403 `not_on_entry` (not author or participant), 409 `already_shared`, 409 `link_member`, 422 `not_done`.
   - `POST /care-log` and `POST /care-log/{id}/complete` accept `shareWithElders: bool = False`. True with planned → 422 `not_done`; with flag off → 404 `sharing_disabled`. Same transaction as save, plus fast-path background task.
   - `report_care_drafts`: create/update accept `shareWithElders: bool = False` (422 `not_done` if planned, 404 `sharing_disabled` if flag off); schema returns `shareWithElders`. At submit, if `share_with_elders` is true (and flag is on), share the created entry by its writer in the same transaction and schedule fast-path tasks.
   - `POST /care-log/{id}/seen` (`careLog: view`) → 204. Sets `seen_at` once for caller if they are a recipient with `seen_at` null; otherwise no-op 204. Marks caller's `user_notifications` with `subject_key = care_log_share:{id}` read.
   - `CareLogEntrySchema` gains `share` (`null` or `{ sharedBy: { memberId, name }, sharedAt, recipientsPending, recipients }`, where `recipients` is `null` for anyone except sharer and recipients, ordered seen first by `seenAt` asc then by name) and `canShare: bool`.
4. **Outbox event & consumer.**
   - Event `care_log_entry.shared`, `schema_version = 1`, `aggregate_type = "care_log_entry"`, `next_attempt_at = created_at`, `expires_at = created_at + 24 h`, plus fast-path background task.
   - Consumer: if entry gone/deleted/no longer done → `processed`, no deliveries, share left with no recipients. Otherwise fetch `with-permission careLog:all` outside DB transaction, keep users linked to a member, drop sharer and entry's people, write `CareLogEntryShareRecipient` rows + `recipients_resolved_at`, hand to `notifications/` (`category = "care_log_share"`, `template = "care-log.shared"`, `data = { actorName, kind, occurredOn, reason: "elder" }`, `path = "/care-log/{id}"`, `subject_key = "care_log_share:{entryId}"`).
5. **Preferences.**
   - `careLogShare` in `EmailSwitchesSchema` / `PushSwitchesSchema` / `EmailSwitchesUpdateSchema` / `PushSwitchesUpdateSchema` (`email`, `available`, `push`, `availablePush`). `available` / `availablePush` are true only when the flag (and push flag) is on AND the caller has `careLog: all`.
6. **Tests & verification.**
   - Add unit/integration tests covering all rules, error codes, visibility, ordering, draft submit sharing, seen/read, preferences, and consumer logic.
