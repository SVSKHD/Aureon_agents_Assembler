# Phase 5, Workstream E: HDD-backed artifact store

Large binaries from agents live on the HDD. Their metadata lives in Postgres. The existing
artifact APIs and their limits are unchanged:

- `plugins.artifacts`: sandbox bundles, at most 2 MiB, held in Postgres.
- `ai.artifacts`: text, at most 1 MiB.

| | Where |
|---|---|
| Bytes | `ARTIFACT_STORE_ROOT`, default `DATA_ROOT/ai-storage/artifacts` (HDD). Layout: `<agent>/<id[:2]>/<id>`; temporary files in `.tmp/` |
| Metadata | `ai.blob_objects` (migration 0058): owner, agent, name, type, size, sha256, state, retention, verification |
| Code | `app/artifacts/store.py`, API `/api/v1/artifact-store`, CLI `python -m app.workers.artifact_store`, `scripts/ops/artifact-backup.sh` |

The store is **off by default** (`ARTIFACT_STORE_ENABLED=false`). Its settings are read by
`app/artifacts/config.py` (environment and `.env`, like every setting), not by
`app/core/config.py`: that module is in built-in plugins' locked closures, and changing it would
make published plugin versions non-executable. Production stays off until
deployment is approved.

## Requirements and how they are met

### Fail closed

Every read, write and delete first runs `check_root`. It refuses (API 503
`artifact_store_unavailable`, CLI exit 3) when:

- the store is disabled;
- the HDD marker `DATA_ROOT/.spasta-data-mounted` is missing, meaning the disk is not mounted;
- the root is outside `DATA_ROOT`, is missing, or sits on a different filesystem from the
  marker;
- for writes, free space is below `ARTIFACT_STORE_MIN_FREE_GB`.

There is no fallback path. A delete is refused while the HDD is unavailable, so a row is never
tombstoned while its file may still exist.

### Per-agent quotas

`ARTIFACT_STORE_QUOTA_MB_PER_AGENT` (default 5120) and `ARTIFACT_STORE_MAX_OBJECT_MB` (default
512).

- Each upload declares its size and is reserved under
  `pg_advisory_xact_lock(hashtext('blob_quota'), hashtext(agent))` in its own committed
  transaction. Concurrent uploads cannot overshoot the quota.
- A reservation abandoned by a crash keeps counting until the sweep releases it.

### Retention

- `expires_at = stored + ARTIFACT_STORE_RETENTION_DAYS` (default 90).
- `--sweep` deletes expired objects and releases uploads stuck in `writing` for longer than
  `ARTIFACT_STORE_STALE_WRITE_HOURS`. `--dry-run` reports only.
- The sweep is **not scheduled**. Scheduling it is part of the deployment approval.

### Ownership and isolation

- Paths come only from a UUID and a validated agent id (`^[a-z][a-z0-9_.-]{0,63}$`), never from
  a user-supplied name.
- Directories are created with mode 0750 and files with 0640.
- API reads are owner-scoped. An admin sees everything; anything else gets 404.
- Uploads over HTTP are admin-only. Agents inside the app call the store directly.
- The app role cannot DELETE rows (`roles.sql` section 4d). Deleted objects stay as tombstones.
- A trigger keeps id, agent, owner, reservation and checksum immutable, and allows only the
  state transitions writing → stored or deleted, and stored → deleted.

### Checksums

- The SHA-256 is computed while streaming. The file is fsynced, renamed into place and its
  directory fsynced.
- Downloads carry `X-Content-SHA256`.
- `POST /objects/{id}/verify` and the CLI `--verify --mbps 20` re-hash files under a bandwidth
  cap and record `verify_ok`.

### Backup and restore

- The metadata is in the nightly database dump (schema `ai`).
- The bytes are mirrored by `scripts/ops/artifact-backup.sh` into `BACKUP_DIR/artifacts-mirror`
  with rsync `--bwlimit` (default 20 MB/s). The mirror is append-only.
- `--restore` copies back only missing files (`--ignore-existing`). Then `--verify` re-hashes
  every object against Postgres.
- The mirror sits on the same HDD as the other backups. It protects against deletion and
  corruption, not disk failure; this limit is shared with the existing nightly backups.

### Monitoring

- `GET /artifact-store/status` reports availability with its reason code. Admins also see free
  and total bytes.
- It also reports usage per agent: stored objects and bytes, reservations, quota, and failed
  verifications.
- CLI `--status` and `--orphans` report files that no row accounts for. Orphans are reported,
  never deleted.

## Rollback

Migration 0058 is `keep_data`. The downgrade drops `ai.blob_objects` only while it is empty;
otherwise `deploy.sh` stops with "ROLLBACK BLOCKED" and notifies the owner. The files on the
HDD are never touched by a migration.

## Tests

`tests/test_artifact_store_db.py` (7 tests):

- Fail closed in every refusal case, with nothing written anywhere.
- Upload, read, verify (including detected tampering) and delete through the API, with owner
  isolation and file modes.
- 503 when the HDD marker disappears.
- 6 concurrent uploads against a 1 MiB quota: exactly 3 stored. Per-agent quotas, a size
  limit, and a path-traversal agent id refused.
- A short body leaves no file and no live reservation.
- Sweep (dry run and real) and orphan detection.
- Trigger immutability.
- The 0058 downgrade refuses while the table has data and works when it is empty.
