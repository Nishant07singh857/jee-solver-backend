# Firestore backup / restore runbook

Owner/operator runbook (Guide Layer 6). Nothing here runs from the
app: backups are a Google Cloud / Firebase console concern, and the
steps below need the project owner's Google account. No project id,
bucket name or credential is stored in this repo — fill in the
`<PLACEHOLDERS>` from your own console.

Collections the backend uses (all in the default Firestore
database): `users`, `questions`, `userProgress`, `userBookmarks`,
`quizResults` (server-written), `mistakeBank`, `quizSessions`,
`progressRecords`, `battles`, `battlePrivate` (server-only answer
keys), `coinAwards`, `storePurchases`, `mockAttempts`,
`assessmentAttempts`, `matchmakingClaims`, `assessmentClaims`,
`mockClaims`, `notifications`, `_health` (readiness probe doc,
may not exist). A full-database export
covers all of them; do not export a subset unless you mean to.

## What to enable first (owner console, one-time)

1. **Point-in-time recovery (PITR)** — Firebase console →
   Firestore Database → Disaster recovery (or Google Cloud console
   → Firestore → Disaster recovery) → enable PITR. Gives
   minute-level restore for the retention window shown there
   (7 days at time of writing). This is the fastest recovery for
   "someone/something just deleted or corrupted data".
2. **Scheduled backups** — same Disaster recovery screen → create
   a backup schedule (daily is a sane default; pick a retention,
   e.g. 14–30 days). Managed backups restore to a **new**
   database, they do not overwrite in place.
3. **Export bucket** — create a Cloud Storage bucket for manual
   exports, e.g. `gs://<PROJECT_ID>-firestore-backups`, in the
   same region as Firestore, with a lifecycle rule deleting
   objects older than your retention (e.g. 30 days). Restrict the
   bucket to owner/admin accounts only: an export contains every
   user's data, including server-only collections.

Check current pricing/retention in the console before enabling —
PITR and scheduled backups are billed features.

## Manual export (before risky changes / migrations)

Requires the `gcloud` CLI authenticated as an account with
Firestore export permission on the project (owner, or
`roles/datastore.importExportAdmin` + bucket write access):

```bash
gcloud config set project <PROJECT_ID>
gcloud firestore export gs://<PROJECT_ID>-firestore-backups/$(date +%F-%H%M) \
  --database='(default)'
```

Wait for the operation to finish (`gcloud firestore operations
list` shows progress; the command prints the operation name).
Record the export path + date in your ops notes. Exports are
consistent snapshots; the app can keep running during export.

## Restore

**Prefer restoring into a new database/project first**, verify, and
only then decide how to cut over. Importing over the live database
merges documents by id (existing docs with the same id are
overwritten, docs created after the backup are *not* deleted), so
an in-place import is a merge, not a time machine.

From a manual export, into a new database in the same project:

```bash
# 1. Create the target database (console or gcloud), same location.
gcloud firestore databases create --database=restore-check \
  --location=<FIRESTORE_LOCATION>

# 2. Import the export into it.
gcloud firestore import gs://<PROJECT_ID>-firestore-backups/<EXPORT_FOLDER> \
  --database=restore-check
```

From PITR or a scheduled backup: use the Disaster recovery screen
in the console (restore/clone to a new database) — it walks through
choosing the timestamp/backup and target database.

Then verify before any cutover:

- Document counts per collection look sane (console → Firestore →
  each collection; compare `users`, `coinAwards`, `battles`).
- Spot-check one known user doc (coins/streak) and one
  `battlePrivate` doc exists for a finished battle.
- Point a staging backend at the restored database/project and run
  the smoke checks: `GET /api/v1/health`, `GET /api/v1/ready`
  (with `HEALTH_DEEP_CHECK=true`), sign in, leaderboard, one mock
  submit. The backend picks its project from the service-account
  credential, so staging needs its own credential for the restored
  project — never copy production credentials around to test.

Cutover options, in order of safety: (a) keep the restored
database as the new production database and update the app's
Firebase config/credentials to match; (b) in-place import over the
live database during a maintenance window, accepting merge
semantics above. Option (b) with writes still flowing can resurrect
stale coin balances — stop writes first.

## Rules and indexes are not in the export

Firestore exports contain data only. `firestore.rules` and
`firestore.indexes.json` live in this repo and deploy separately:

```bash
firebase deploy --only firestore:rules,firestore:indexes \
  --project <PROJECT_ID>
```

After a restore to a new project/database, deploy rules + indexes
before letting clients in, and wait for composite indexes to finish
building (console → Firestore → Indexes) — battle matchmake and
notification listing fail until their indexes exist. Index build
time grows with collection size; on a large restore this can take
a while.

## What is NOT covered by a Firestore backup

- **Firebase Auth users** — export separately if needed
  (`firebase auth:export`); password hashes export in a
  Firebase-specific format. Losing Auth while keeping Firestore
  orphans every `users/{uid}` doc.
- **Cloud Storage files** (if/when user uploads land there) —
  bucket versioning/lifecycle is a separate setting.
- **App config/secrets** — env vars live in the hosting provider;
  keep an owner-only record of which variables exist (names in
  `.env.example`), never values in this repo.
- **Redis** (rate-limit counters) — disposable by design; losing
  it only resets rate-limit windows.

## Suggested cadence

- PITR on, scheduled daily backup on (owner console, above).
- Manual export before any data migration script
  (e.g. `scripts/migrate_legacy_coins.py`) or rules change.
- Restore drill into a scratch database once a quarter; a backup
  that has never been restored is a hope, not a backup.
- After any restore: rotate nothing by default, but if the
  incident involved credential exposure, revoke the old Firebase
  service-account key in the console and issue a new one.
