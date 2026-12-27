# 54. Spasta Studio

The backend for MotionDozze, SVSKHD and SevenHills Tirupati: projects, revisions, approvals and
background work. `/api/v1/studio`, code in `app/studio`, tables in schema `studio`.

Aquakart is not part of Studio. Its reels, approvals and publishing stay in Aqua CRM; a CHECK
constraint refuses a brand id that starts with `aqua`.

## Who may do what

The person is the signed-in Spasta user (the existing session and CSRF header). Permissions are
per person and brand, in `studio.brand_grants`:

| Capability | Allows |
|---|---|
| `view` | see projects, jobs, approvals and accounts; play media |
| `edit` | import folders, save revisions, cancel jobs |
| `approve` | approve a revision, withdraw an approval |
| `publish` | schedule, cancel and resolve publications |
| `connect` | connect and disconnect publishing accounts |

- Without a grant a brand answers 404, for administrators too. Administrators manage grants with
  `GET /grants` and `PUT|DELETE /brands/{brand}/grants/{user_id}`, and can grant themselves access.
- After the migration there are no grants. Nobody sees a brand until someone is given access.
- Every grant, import, revision, approval, withdrawal and cancellation writes `audit.audit_events`
  (`studio.*`) with the person, brand and object.

## Projects and revisions

`POST /brands/{brand}/imports {folder, idempotency_key}` queues the registration of
`projects/<brand>/<folder>/` (manifest v1). The worker checks every path, size and checksum and
registers the files where they are. The same folder with the same content is a no-op; other
content under a known folder or project id is a 409.

A revision is immutable. `POST .../revisions` needs the `base_revision` it was made from; an older
base is a 409 `revision_conflict`. Two hashes describe it:

- `content_hash`: everything, including title and caption;
- `visual_hash`: only what a render depends on. Changing the caption keeps it, so nothing
  re-renders.

`render_required` is false while picture and sound equal the imported video: the original file is
then the export.

Lists never contain timelines; `GET .../revisions/{n}` returns the full one.

## Approvals

An approval stores the exact artifact: SHA-256 of the video, cover and other media, the title and
caption, and for each destination its account, post type, title, caption and options. The files
are read and verified before it is stored. A text override for one destination is part of the
artifact, so it cannot be published without having been approved.

One approval is active per project. A new revision or another approval ends it
(`invalidated`), a person can end it (`withdrawn`).

Studio does not use `ApprovalGate` (docs/23). That gate is for administrators and executes at
once; a Studio approval is given by a brand's approver and used later by a schedule. The rule is
the same: hashes are compared again before anything is sent.

## Background jobs

`studio.jobs`, run by `python -m app.workers.studio` in lanes. A claim is a lease:

- `FOR UPDATE SKIP LOCKED` under an advisory lock; brands take turns, each with its own slot;
- every worker write checks its lease token, and a job's results are committed together with its
  end, so a worker that was presumed dead cannot overwrite its successor;
- an expired lease queues safe work again (up to `max_attempts`); paid or external work becomes
  `needs_review` and is never repeated automatically;
- progress is written with the heartbeat, every 15 seconds.

## Files

`DATA_ROOT/STUDIO_DIR` on the HDD. Nothing is read or written unless the disk's marker file exists
and the directory is on the same filesystem, and nothing new is written below
`STUDIO_MIN_FREE_GB`. Paths are opened from directory handles without following symlinks; hard
links are refused. Whole files are read at import, approval and sending only. Playing and seeking
compare size, mtime and inode with the registered file.

A restore from backup gives files new inodes: re-register them (planned with retention) before use.

## Operating it

1. Migrate (0059), then re-run `deploy/sql/roles.sql` as after every new schema.
2. An administrator grants access.
3. `docker compose --profile studio up -d studio-worker`: at most 2 CPUs with a low weight, 2 GB.

If the Phase 5 pull requests (0056-0058) merge first, set `down_revision` of 0059 to the new head.
