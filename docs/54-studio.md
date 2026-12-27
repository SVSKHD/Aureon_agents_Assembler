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

## Publishing accounts

| | Instagram | Threads | YouTube |
|---|---|---|---|
| Login | Instagram API with Instagram Login | Threads API | Google OAuth, offline |
| Post types | reel, image, carousel (2-20), story | text, image, video, carousel (2-20) | video, short |
| Login lasts | 60 days, renewed 20 days before | the same | until revoked |

`POST .../accounts/connect {platform}` returns the platform's login page. The state is bound to
the person, their Spasta session and the brand; the platform's redirect is public and only stores
the code (encrypted, once), and `POST .../accounts/connect/complete` finishes it with the session
and CSRF header (`app/studio/oauth.py`). One external account belongs to one brand at a time.

Tokens are encrypted with `SETTINGS_MASTER_KEY`, sealed to their brand and account, never returned
or logged, and rotated by `python -m app.workers.settings_key rotate` with the runtime settings.

Instagram has two ids for one account. The token exchange returns the app-scoped one; `/me` returns
it as `id`, and the professional account id as `user_id`. Studio stores and publishes with the
second.

## Publications

`POST .../projects/{id}/publications {approval_id, slots: [{account_id, publish_at}]}`. The request
has no text or media: what is sent is the approval's stored artifact.

```
scheduled -> processing -> publishing -> published
                                      -> needs_review -> published | failed (a person decides)
scheduled -> missed        processing -> failed        scheduled, processing -> cancelled
```

- `failed`, `missed` and `cancelled` always mean that nothing was posted. `needs_review` means that
  nobody knows; look at the account.
- `processing` is repeatable: Meta containers, or a private YouTube upload. Network errors, 429 and
  5xx only delay it.
- `publishing` starts in one transaction that checks the approval (status and hash), the account,
  the deadline and the worker's lease. The call that makes the post visible is made once. If its
  answer is lost, the worker looks for the post for 30 minutes and then asks a person; it never
  sends again.
- One post per project and account (a partial unique index), except after `cancelled`.
- A slot in the past is refused. A post that could not go out within
  `STUDIO_PUBLISH_MAX_LATE_MINUTES` after its slot is `missed`; reconnecting an account later does
  not send it. `reschedule` starts a new attempt.
- An edit or withdrawal cancels posts that are not sent yet. Approving the same content again keeps
  their slots.
- Each brand has its own slot in the `publish` lane, so an upload or crash of one brand does not
  delay the others.
- `POST .../resolve {outcome: published, post_id}` looks the id up on the account first;
  `{outcome: not_posted}` states that you looked, and allows a new attempt.

Instagram's quota is read from the API before each post (its pages say both 50 and 100 per day).
Duration, codec and frame rate are checked by the platforms, not here yet.

Meta downloads media from `GET /api/public/studio-media/{token}`: a random secret stored as a hash,
valid for at most three hours and only while that post is being prepared. `/api/public/` already
passes Cloudflare Access and nginx. YouTube is sent the bytes.

A YouTube post that is cancelled or fails after its upload leaves a private video on the channel.

Contracts were read on 2026-12-27 in Meta's `content-publishing`, `ig-user/media`,
`ig-user/media_publish`, `content_publishing_limit`, Threads `posts`, `troubleshooting` and
`long-lived-tokens`, and Google's `using_resumable_upload_protocol`, `videos`, `videos/insert`,
`videos/update` and `thumbnails/set` pages. **Everything is tested against fakes only; no live
account has been used.**

## Scheduler tasks and alerts

With `STUDIO_PUBLISHING_ENABLED=true` the existing scheduler gets `studio-publications-watch`
(every 10 minutes: deadlines that passed while no worker ran) and `studio-accounts-refresh`
(daily). `alerts_dispatch` reports posts that need a person, failed or were missed in the last
day, and accounts to reconnect.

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

1. Migrate (0059, 0060), then re-run `deploy/sql/roles.sql` as after every new schema.
2. An administrator grants access.
3. `docker compose --profile studio up -d studio-worker`: at most 2 CPUs with a low weight, 2 GB.

To publish, also:

4. Create the platform apps and register the callback
   `<STUDIO_PUBLIC_BASE_URL>/api/v1/studio/oauth/{instagram|threads|youtube}/callback`.
5. Set `STUDIO_PUBLIC_BASE_URL`, the app ids and secrets, and `STUDIO_PUBLISHING_ENABLED=true`;
   restart the API, `studio-worker` and `scheduler`.
6. Connect a test account first and post to it. Meta and Google may require app review before
   other accounts can be connected; a Google app in testing mode loses its logins after a few days.

`STUDIO_PUBLISHING_ENABLED=false` stops everything: posts that come due then fail as
`publishing_disabled`, and nothing is sent.

If the Phase 5 pull requests (0056-0058) merge first, set `down_revision` of 0059 to the new head.
