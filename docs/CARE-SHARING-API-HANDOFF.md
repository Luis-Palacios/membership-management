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
| 7. PR #90 review fixes | ✅ | `c989ad5` |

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

---

# Part 2: the conversation (membership-management)

Rules 16–29 and *Contracts → membership-management → Part 2* of `../docs/specs/care-sharing.md`. One thread per done care log entry, outside cares, shown in the Conversations inbox next to report threads, with comment notifications behind `CARE_LOG_CONVERSATION_NOTIFICATIONS_ENABLED`. auth-server adds templates `care-log-conversation.new` / `.reply` in parallel (contract fixed by the spec). Same branch name `feature/care-sharing` (Part 1's was merged and deleted).

## Progress (Part 2 log)

| Stage | Status | Commit |
| --- | --- | --- |
| Handoff Part 2 written | ✅ | `c3f4c15` |
| 1. Migration & models (`care_log_conversations`, comments, revisions, reads, notify state) | ✅ | `e57ad13` |
| 2. Flag `CARE_LOG_CONVERSATION_NOTIFICATIONS_ENABLED`, token check, `.env.example`, worker gating | ✅ | `7f1d110` |
| 3. Thread service, routes, schemas (`conversation`, `canComment`, share `message`, `has_conversation`) | ✅ | `fea7d09` |
| 4. Inbox: care threads in list, counts, read-all, badge, dashboards | ✅ | `32e6cc6` |
| 5. Event `care_log_conversation.comment_added`, consumer, in-app read on open | ✅ | `5423931` |
| 6. Preferences (`careLogConversation`) | ✅ | `c7583e5` |
| 7. Seed | ✅ | `0e0b48c` |
| 8. Tests & final verification | ✅ | `cc3800c` |
| 9. Review: a share's message comment doesn't notify the share's recipients (`fromShare`) | ✅ | `a9d7906` |
| 10. Review: care threads filtered by a group only for callers who reach it (care rule 52) | ✅ | `6a28663` |
| 11. Review: `shareMessage` on create, complete and queued entries (rule 22), migration `b3c1d7e9a2f4` | ✅ | `0b59cc9` |
| 12. PR #91 bot review: unlinked readers get the API's scopes in the consumer, `canComment` needs `careLog: view` too, the inbox skips a thread deleted mid-page | ✅ | *(this commit)* |

## Plan per stage

1. **Migration & models.** Own tables modelled on the report ones (status and `last_*` columns, unique `care_log_entry_id`), comments, revisions, reads. Also `care_log_conversation_notify_state` for the rule 26 throttle (the spec's migration list omits it: deviation). Alembic check and downgrade/upgrade round trip.
2. **Flag.** Config, `.env.example`, `INTERNAL_API_TOKEN` check, worker gating, as `CARE_LOG_SHARE_NOTIFICATIONS_ENABLED`.
3. **Thread.** Service (rules 18–21), routes `GET|POST /care-log/{id}/conversation[/comments]`, `PATCH|DELETE /care-log-conversation-comments/{id}`, `POST /care-log-conversations/{id}/read|resolve|reopen`, `CareLogEntrySchema.conversation` + `canComment`, share `message`, 409 `has_conversation` when moving into a care, deleted entries hide the thread.
4. **Inbox.** `careLogEntry` on items, nullable `group`/`report`, care threads in every tab and count for `careLog: view`, group filter via care rule 52 reach, read-all, badge and other readers of the counts.
5. **Event and consumer.** Recipients per rule 25, throttle per rule 26, category `care_log_conversation`, subject key `care_log_conversation:{id}`, read on open.
6. **Preferences.** `careLogConversation` in the four maps, for everyone with `careLog: view`.
7. **Seed.** One or two care conversations if natural.
8. **Tests and verification.**

## Deviations

- Added table `care_log_conversation_notify_state` (rule 26 throttle); the spec's migration list omits it.
- The outbox event is written in stage 3 (`write_comment`), not stage 5; the consumer is stage 5.
- `CareLogInvalidError` and `EntryGoneError` moved to `data/care/errors.py` (re-imported by `services.py`) to avoid an import cycle.
- Rule 22 on the checkbox paths (review fix): `shareMessage` (trimmed, at most 4000, empty means none) on `POST /care-log`, `POST /care-log/{id}/complete` and report care drafts create/update. Sent without `shareWithElders: true` it is a 422 `share_message` (decision: refuse, not ignore). A message on an entry inside a care is 409 `inside_care` (also on `POST /share`). A queued entry keeps it in `report_care_drafts.share_message` (own migration `b3c1d7e9a2f4` on top of the Part 2 one; `ReportCareDraftSchema.shareMessage`, null without) and the submit writes the comment in its transaction as `POST /share` does, on the side its stored perms give (`smallGroups: all` means elders).
- Care thread group filter (care rule 52, review fix): `smallGroupId` on the inbox and read-all lists / marks care threads only when the caller reaches the group (`careLog: all` or the group in their small group scope), as the calendar's `groupId` does. Outside the reach no care thread is listed and read-all leaves them; report threads and the counts behave as before.
- Double notification (decided in review): the first comment a share's message writes carries `fromShare: true` in its event payload (additive, `schema_version` stays 1). Its consumer does not notify the share's recipients (the `care-log.shared` notification does); the entry's author, participants and commenters are still told (rule 25, minus the commenter). Later leaders'-side comments notify the share recipients as rule 25 says.
- `entry.conversation` is null without `careLog: view`.
- The inbox, `/counts` and `/read-all` no longer 403 someone with `careLog: view` but no report permissions. Care rows have `group` and `report` null.
- `move_preview` also returns 409 `has_conversation`.
- Resolve and reopen need `careLog: view` and a linked member (409 `link_member`); comment, edit and delete need `careLog: create`.
- The 60 s head start and fast path follow the report conversation event.
- Inbox thread ids of the two kinds can collide; clients key rows by `careLogEntry != null`.
- Seed: the second (resolved) thread is created only if a done, non-care entry by a `seed-user-*` author exists; the last run produced one thread.
