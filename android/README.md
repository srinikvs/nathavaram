# Nathavaram Android client

Offline-first Kotlin/Compose app for the Nathavaram voter list. It keeps a local Room copy, lets an operator search and edit one record at a time without a network, and syncs with the server through `GET /api/sync/pull` and `POST /api/sync/push` exactly as described in [`docs/SYNC.md`](../docs/SYNC.md). Fields come from [`docs/SCHEMA.md`](../docs/SCHEMA.md).

This is an internal build. It is not prepared for any store listing.

<!-- Login rate limiting is queued and must land before any test deploy. -->

## Scope

- Regular-user flow only: sign in, search, view/edit one record, add a record, review sync conflicts.
- No bulk export, import or mass delete, in the UI or in the API calls. No user management.
- The only endpoints used are `POST /api/auth/login`, `GET /api/sync/pull` and `POST /api/sync/push`.

## Build and test

Requires JDK 17 and an Android SDK (`ANDROID_HOME` or an untracked `local.properties`). Gradle 8.9 and AGP 8.5.2.

`gradle/wrapper/gradle-wrapper.jar` is not committed. Download it first (for example `gradle wrapper --gradle-version 8.9` with a local Gradle), then:

```bash
cd android
./gradlew testDebugUnitTest     # JVM tests only, no emulator
./gradlew assembleDebug
```

Robolectric downloads its Android jar on the first test run, so that run needs network access.

## Server address

A fresh install uses the built-in default `https://nathavaram.duckdns.org` (no trailing slash), so first run goes straight to sign-in. The address can still be changed on the **Server address** screen. A 401 from a revoked or expired token clears the stored token and returns to sign-in with "Sign in again". Release builds accept `https://` only and the network security config disables cleartext. The debug build alone allows `http://` (`src/debug/res/xml/network_security_config.xml`) so a developer can reach a local server, for example `http://10.0.2.2:8000` from the emulator.

## How it works

| Piece | File |
| --- | --- |
| Room tables (database version 8): `voters` (SCHEMA columns plus `dirty`, pending-approval fields + server snapshot JSON, local CAS revisions, pending-absent count, **`voter_id` PK**), `sync_state`, `conflicts` | `store/Entities.kt`, `store/Daos.kt`, `store/Migrations.kt` |
| Save: validates, uppercases VoterId, canonical Local/Non-Local and party, stamps `updated_at`, sets `dirty`, queues a sync. Adding a VoterId that is only a soft-deleted row revives that row | `store/VoterRepository.kt` |
| Merge and conflict rules (pure) | `sync/SyncMerge.kt` |
| Push then pull loop, per-item results | `sync/SyncEngine.kt` |
| WorkManager (needs network, exponential backoff, 15 min periodic) | `sync/SyncScheduler.kt`, `sync/SyncWorker.kt` |
| HTTP, `Authorization: Bearer` only (no cookies, no CSRF header) | `net/HttpApi.kt` |
| JWT in EncryptedSharedPreferences | `security/TokenStore.kt` |

Sync behavior:

- Dirty rows are pushed as full snapshots with `base_revision` set to the last revision seen for that voter (omitted for a row never synced). The key on the wire is `voter_id`; there is no row id.
- Every result is applied on its own, so one `conflict` never drops the rest of the batch.
- `applied`: the row is replaced by `server_record` and the dirty flag is cleared. If the operator edited the row again while the push was in flight, the newer edit stays dirty.
- `conflict` / `forbidden`: the server row replaces the local one and an entry appears under **Review** with the differing fields. (`voter_id_conflict` no longer exists: the same `voter_id` is the same record, so two devices that add it offline merge by last-write-wins.)
- `pending_approval`: the local edit is kept. When the pushed draft is still current, dirty is cleared and pending request id/status plus minimized `PendingMeta` are stored. If the operator edited again during the push (`localRevision` advanced), the newer draft stays **dirty** but still records `pendingChangeRequestId` and `pendingSubmittedRevision` = the pushed draft's revision so a later `pending_exists` cannot clean-link the newer edit to the older request. On **Approve**, markers clear and dirty stays false when the submitted revision still matches — the next pull applies the approved row; a newer dirty draft is preserved with a Review note. On **Reject/Cancel**, markers clear with `dirty=false` (including creates, so they are never re-pushed); the server bumps the voter revision so the next pull restores the unchanged server row for updates; a generic Review note (reason length only) is shown. Hard-delete cancels (prefer `review_code=hard_delete_cancel`) become a local tombstone; discarded drafts appear under Review as **names-only** meta (no field values). Pending status is refreshed by querying the specific request ids this phone holds (`ids=` on `/api/change-requests`); ids missing from successive successful responses clear after a short absence limit with `dirty=true` and a Review note.
- `pending_exists` / concurrent conflict: another request is already pending. Lost-ack linking (clean + attach markers) only when a recorded `pendingSubmittedRevision` equals the pushed draft's `localRevision` and the server returns our request id; otherwise the local draft stays dirty.
- `server_error`: temporary fault; the row stays dirty and a per-row counter increments. After **5** consecutive failures the draft is **parked** (`parked=true`, `dirty=false`) under Review so sync does not retry forever; pulls keep parked values until the operator saves or discards the Review note.
- `validation_error`: the row stays dirty, with the server message under **Review**. Saving the record again clears the note.
- Pull runs until `has_more` is false. Tombstones are stored stripped (only the `voter_id` key is kept) and hidden from search; a newer record for the same `voter_id` revives it. A dirty local row newer than the pulled one is not overwritten; its revision moves up to the one just seen so its next push is not rejected as stale. An older dirty draft replaced by a newer server revision writes a names-only Review note. Parked rows are kept across pulls.
- The cursor is stored only after a page is applied.
- If the phone clock differs from `server_time` by more than 5 minutes, the search screen shows a warning.
- HTTP 403 with code `password_change_required` (at `detail.code` or top-level `code`) is a forced password change, not a generic error. Login or sync stops (no retry), sign-in and the search screen show a message to change the password on the web change-password page and sign in again, and the flag clears on the next successful sync or sign-in. There is no in-app change-password screen. Any other 403 stays a plain HTTP error. Parsing is in `net/PasswordChangeRequired.kt`, text in `ui/ErrorMessages.kt`.

## Local database version

Room schema is **version 11** (CAS revisions, settle absences, `server_error_count`, `parked`,
minimized pending/conflict JSON; v10 scrubs leftover conflict values; v11 adds park).
Migrations 1→2 … 10→11 are registered in `VotersApp`.

## Upgrading the local database (v2 → v3)

`Migrations.MIGRATION_2_3` rebuilds the `voters` table so `voter_id` is the primary key, mirroring server migration `0007`: `bs_no_2024`, `surname`, `c_city` become `booth_s_no`, `last_name`, `current_city`; `address` becomes `street` with a leading `H.No <n>,` split into `house_no`; `panchayath` and `mandal` are added; `gender`, `permanent_address` and `profession` are **dropped** (their values are not kept). Dirty rows keep their flag and revision, so pending edits still sync. If two rows ever shared a `voter_id` the newest `updated_at` is kept. The `conflicts` review notes are cleared because they were stored in the old shape. This app version needs the server version that has migration `0007`; an older app cannot sync with it.

## Privacy

No `Log.*` calls are used anywhere. The token, password and voter fields are never logged, and API errors carry fixed messages, never response bodies. `allowBackup` is off. **On-device minimization (#72):** while a change request is pending, Room stores only a `PendingMeta` blob (voter id, revisions, changed field names, and values for fields the operator themselves changed) — never a full server row. `ConflictEntity.localJson` uses the same projection; `serverJson` is always null. After Reject/Cancel/Approve, authoritative server values come from the next pull (or a fresh API fetch), not from a local restore snapshot. Reviewer free-text notes are not stored on the phone (generic “Rejected by reviewer (note:N)” with length only). Hard-delete / no-baseline Review notes store **field names only** (no values). Migrations 8→9 / 9→10 rewrite existing Review `local_json` to names-only PendingMeta (keeping kind), null `server_json`, and attach a one-time privacy notice (`R.string.conflict_privacy_upgrade`) so the operator knows why details disappeared. **The `voters` table still holds full PII in unencrypted Room**; SQLCipher / Android Keystore encryption is tracked for before real production data — not in this PR. Tests use synthetic data only (fake names, `90000000xx` mobiles, `ZZZ00000xx` voter ids).

## Not done

- Release signing and store publishing, by design.
- No in-app delete, since delete is admin-only on the server.
- No instrumented (emulator) tests, and no WorkManager worker test.
