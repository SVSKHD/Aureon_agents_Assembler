# 55. Spasta Studio: handoff to the ASTRA frontend

The contract is `docs/openapi-studio.json` (79 paths). How each interface, patch, generation request and MCP
tool of the Phase 2 editor maps to it: **docs/58-studio-phase2.md**. Generate types from it. A test fails when the
API and that file differ; `python scripts/export_studio_openapi.py` writes it again, and the diff
shows what the frontend has to follow. The rules behind the API are in docs/54-studio.md.

No ASTRA code was changed. The API is not deployed yet.

**Frozen on 2026-12-28 (B20).** Since B19 only additions: five routes (`/content`, `/content/scans`,
`/content/{id}`, `/projects/{id}/labels`, `/health`), fields in narration, project, performance and weekly
report, new values of `facet` and of a recommendation's `code`, and the error `rate_limited`. In
`performance`, `publication_id`, `project_id` and `account_id` may now be null, but only with
`discovered=true`. Treat an unknown `code`, `facet` or `kind` as text to show, never as an error.

## Every request

- Base path `/api/v1/studio`, same origin, `credentials: "include"`. The session is the Spasta one.
- Every request that is not a GET sends `X-CSRF-Token`, the value of the CSRF cookie.
- `x-permission` in the contract names what a route needs: `view`, `edit`, `approve`, `publish`,
  `connect` (per brand, from `GET /brands`), `admin` or `signed-in`. Hide what a person may not do;
  the server refuses it anyway.
- A brand without a permission answers 404, for administrators too. `GET /brands` may be empty: show
  "ask an administrator for access", and to administrators the page for `GET /grants`.
- Times are UTC with offset. Send `publish_at` with its offset. Calendar days, weekly slots and
  report weeks are Asia/Kolkata.
- A request with an `idempotency_key` can be repeated safely. Make one key (8-120 of
  `A-Z a-z 0-9 . _ : -`) when a person starts an action, and keep it for retries of that action.

## Errors

`{"detail": {"code", "message"}}`. The message is one English sentence that can be shown. Signing in
(401), CSRF and the administrator role (403) answer a plain string in `detail`; a malformed request
(422) answers FastAPI's list. Codes that need more than showing the message:

| Code | Do |
|---|---|
| `revision_conflict` | Somebody saved first. Load the project again and let the person apply the change to it |
| `approval_changed` | The project was approved, approved again, or lost its approval since it was read. Nothing was changed. Load the project again and ask the person before ending an approval |
| `render_required` | Offer the export (`POST .../renders`), then approve |
| `parts_missing`, `part_outdated` | Read the render plan again |
| `upload_offset` | `GET` the upload and go on from `offset` |
| `duplicate_publication` | Open the existing post; offer reschedule |
| `account_unavailable`, `reconnect_required`, `insights_not_allowed` | Offer to connect the account again |
| `asset_archived` | Offer restore |
| `asset_purged` | Say that the local file is gone; there is no undo |
| `rate_limited` | Wait a minute; do not repeat by itself |
| `no_content_folders` | Hide "scan" for this brand |
| `queue_full` | Wait for the brand's open jobs |
| `budget_exceeded` | Show `GET .../creative`: budget, used, available |
| `publishing_disabled`, `creative_disabled`, `texts_disabled`, `platform_not_configured` | Switched off on the server; hide or disable the action |
| `storage_unavailable`, `storage_low` | The media disk needs an administrator |

## Background jobs

A 202 answers a job. `GET /brands/{brand}/events` (an EventSource) tells every change of every job of
the brand, with its progress each second; one stream per page is enough. After each `hello` with
`resumed: false`, read the lists you show once. When it cannot be opened,
poll `GET /brands/{brand}/jobs/{id}` every 2 seconds, after a minute every 10, and stop while the
page is hidden. The polled progress moves only every 15 seconds.

`queued -> running -> succeeded | failed | cancelled | needs_review`. `needs_review` means that
paid or external work ended without a known result. It is never repeated by itself; say so.
`error_code` and `error` are set on `failed` and `needs_review`.

`progress` is 0 to 100 and `result` depends on `kind`. Lists in results are cut to the first entries; use the
counts beside them.

| `kind` | `result` when it succeeded |
|---|---|
| `import` | `project_id`, `created` |
| `asset` | `asset_id` |
| `render`, `proxy`, `overview` | `asset_id`, `reused` |
| `part` | `part`, `key`, `reused` |
| `qa` | `asset_id`, `readable` |
| `library` | `item_id`, `reused` |
| `creative` | a new project: `project_id`, `created`; otherwise `assets`, `parts`, `parts_missing`, `refused`, and for narration `segments_missing` |
| `image` | `assets` |
| `publish` | `publication`; read the publication itself for its state |
| `retention` | `moved`, `deleted`, `missing`, `bytes` (the nightly one also counts leftovers) |
| `recheck` | `checked`, `updated`, `missing_count`, `changed_count`, `missing`, `changed` |
| `backup` | copying: `copied`, `bytes`, `left`, `failed_count`, `checked`, `damaged`; restoring: `restored_count`, `accepted`, `lost_count`. Also set when it failed |
| `discover` | `items`, `new`, `missing`, `complete`, `folders`, `bytes_read`, `other_brands` |

## Screens and their calls

**Project list.** `GET /brands/{brand}/projects?state&cursor&limit`: pass `next_cursor` on until it is
null. Items are summaries without timelines.

**New project.** `POST /brands/{brand}/projects` with `{title, aspect, fps, brief}`, or `{timeline}` for the first save of
one made in the browser: 201, or 200 when it is there already. Files come after that (docs/58, "Files of a project
made in the browser").

**Import.** `POST .../imports {folder, idempotency_key}`, poll the job, open the project.

**Project.** `GET .../projects/{id}`: assets, current title and caption, active approval. Play
`asset.url` in a `<video>`; it supports ranges. `url` is null while a file is archived or deleted.

**Editor, imported video** (`native: false`).
1. `POST .../proxies {asset_id}` once and seek in the proxy; its frame numbers are the original's.
   `GET .../assets/{id}/overview` names a strip of small pictures and the loudness of the sound; when it
   is not `ready`, `POST .../overviews {asset_id}` once and draw the part that is there; a failed job
   is not tried again for 6 hours.
2. `POST .../cuts {base_revision, segments: [[from, to), ...]}` in source frames. The whole range
   `[[0, frames]]` restores the original.
3. A preview of a cut needs no render: play the kept ranges of the proxy one after another.

**Editor, native timeline** (`native: true`).
1. `GET .../revisions/{n}/outline`, then `/clips?scene_id=` for what is on the screen.
2. `POST .../edits {base_revision, edits}`: up to 200 edits make one revision, or none. `set` is a
   JSON merge patch. Save when a person pauses, not on every key stroke: each save stores a
   whole revision.
   The editor's `Patch[]` go unchanged to `POST .../patches {base_revision, patches, scope}`: split, trim, insert and
   remove frames and the rest. `.../patches/preview` says what they would change and saves nothing.
3. The answer's `changed_parts` names the scenes to draw again. This, not the browser's own cache, decides
   what an export makes.
4. Parts with `drawable: true` are made by Studio when it renders. For the others show
   `unsupported`; the editor delivers them (docs/54, "What another compositor has to deliver"), or a
   creative job of kind `parts` makes them.
5. `unsupported: ["engine_offline"]`: the server's engine was never started; `["compositor_off"]`: drawing is
   switched off. Both are for an administrator.
6. `409 scene_locked`: offer to unlock the scene, as a change of its own.

**Undo.** Revisions never change. Load an older one and save its content as a new revision.

**Upload.** `POST .../uploads {filename, bytes, role}`, then `PUT .../uploads/{id}?offset=` with raw
bytes, one piece after another, each at most `max_piece_bytes`; the answer has the next `offset`.
Then `POST .../complete` and poll the job.

**Export.** `GET .../revisions/{n}/render-plan`, then `POST .../renders`. 200 has `export`: nothing
had to be rendered. 202 has `job`.

**Approvals.** `GET /brands/{brand}/lifecycle` gives every video with its `stage`; `counts` fills the tabs.
Only `waiting` needs a decision: do not derive it from the project list, which does not know what was posted
outside Studio. Show each of `destinations` with its own state. `POST .../projects/{id}/changes
{revision, note}` asks for another version.

**Approve.** `POST .../approvals {revision, video_asset_id?, destinations}`. Show exactly what the
answer's `artifact` holds: for every destination the account, post type, title, caption, media and
options. This is what will be posted. A new revision ends the approval and cancels unsent posts;
warn before saving when there are any.

| Platform | Post types | Options |
|---|---|---|
| instagram | reel, image, carousel, story | `share_to_feed` (reel) |
| threads | text, image, video, carousel | none |
| youtube | video, short | `made_for_kids` (**required**), `privacy`, `synthetic_media`, `category_id`, `tags`, `notify_subscribers` |

**Schedule.** `POST .../publications {approval_id, slots: [{account_id, publish_at}], idempotency_key}`.
One post per project and account. To post now, send a time a minute ahead.

| Status | Show | Offer |
|---|---|---|
| `scheduled` | waiting | reschedule, cancel |
| `processing` | the platform prepares it; nothing is visible yet | cancel |
| `publishing` | being sent | nothing |
| `published` | `permalink`, when there is one | insights |
| `failed`, `missed` | nothing was posted; show `error` | reschedule |
| `cancelled` | nothing was posted | schedule again |
| `needs_review` | **nobody knows whether it was posted; look at the account** | `POST .../resolve` with the post's id, or `not_posted` |

Never offer "try again" for `needs_review`: that is how a video gets posted twice.

**Accounts.** `POST .../accounts/connect {platform}`, then send the browser to `authorize_url`. The
platform sends it to the server, and the server to `STUDIO_CONNECT_PAGE` (now `/dev/studio`; the
frontend may choose another path) with `?studio_connect=<result>&platform=<platform>`. On `ready`,
call `POST .../accounts/connect/complete` from the same browser session, for the brand it was started
for: keep the brand in `sessionStorage`. Other results are `access_denied`, `login_expired`,
`no_pending_login`, `duplicate_callback`, `bad_callback` and `unavailable`: offer to start again.
`GET /publishing` says what is switched on. `POST .../accounts/{id}/check` tests a stored login without
posting: show `ok`, `quota_used` of `quota_total` when known, or `message`. `GET /publishing/setup`
(administrators) lists the missing settings and the callback address to register.

**Calendar.** `GET .../calendar?from&to` for a brand, `GET /calendar` for all of a person's brands.
Entries are the publications themselves. `free_slots` are planned times without a post
(`PUT .../slots`). Aquakart does not appear: its calendar is in Aqua CRM. `planned_drafts` are drafts a
content rule will ask for: show them differently from posts, because nothing is posted.
"Add to queue" is `POST .../projects/{id}/publications/queue`; it answers the chosen times.

**Backup.** `GET .../backup`: show `copied_files` of `files`, the last restore test and `last_error`.
`configured: false` means that every video exists once: say so. `delete_blocked` in `GET .../media` is why
an archived video is not deleted.

**Content rules.** `/content-rules`: say "makes drafts, posts nothing", show the cost per draft times the
runs until `ends_on`, `last_error` in words, and that saving authorizes the cost in your name.

**Insights and reports.** `GET .../publications/{id}/insights`, `/accounts/{id}/insights`, `/reports`,
`/reports/{monday}`. **A missing or null number is "not known". Never show 0 for it.** Show
`posts_unknown` beside a total, `final: false` as provisional, `unit: null` without a unit, and the
report's `notes`. `measures` and `engagement` are since publication, not for the week.
`GET .../performance?days=90&platform=`: `best`, `weakest`, `patterns` and `reuse`, each with the numbers
behind it. Show `posts` and `other_posts` with a pattern, and never word one as a cause. With few posts
the lists are empty: say "not enough posts yet" (`posts_rated`).

`comparisons` (also in the weekly report) show topic, format, opening, time of day and weekday with their
numbers; with `comparable: false` say "too early". `hooks`: `better` says which way is good, `weak` marks a
post to look at, `value: null` is "not reported". Reports from before B20 have these lists empty.
Labels are set with `PUT .../projects/{id}/labels`; offer the words already in use, so that they stay the same.

**Content outside Studio.** `GET .../content` lists what a scan found; `sources: []` means that the brand has no
folder. Show `missing` and `video_available: false` as "file gone, numbers kept". There is no player for these
files. `project_id` links to the project with the same video. Posts are links (`url`), `unconfirmed` is not
"published". `discovered=true` in `performance` adds them; those rows have `content_id` instead of a publication.

**Health (administrators).** `GET /health`: show `problems` in words, disk, worker, runner and waiting jobs.

**AI.** `GET .../creative` for limits and the budget left, `POST .../creative` to start (reason and
`max_usd` are required), `/creative/runs` for costs and, while a run is `started`, its `activity`
(turns, tools, tokens; null until the first answer). `runner.state` `offline`: a started job waits;
say so. `cost_usd: null` is unknown, not free.
`POST .../texts` answers suggestions and saves nothing.

**Edits from a wish.** `POST .../edit-proposals` with `revision`, `scene_id` (null: clips without a
scene), optional `clip_ids` and `instructions`. It costs one answer of Claude and saves nothing. Show
`summary`, the edits, `changed_parts` (rendered again), `kept_parts` and the old and new length. "Apply"
sends `edits` unchanged to `POST .../edits` with `base_revision`; "Discard" sends nothing. `new_media`
says what has to be made or uploaded first. After `proposal_refused` (502) nothing changed, but the
answer was paid: do not repeat it by itself. Moving, trimming, text, volume and timing always go
straight to `.../edits`, without AI. An edit the editor could not open is refused as
`invalid_timeline`, naming the field.

**Checks.** `GET .../revisions/{n}/qa` beside the approval: show `fail` and `warn` with a jump to `at`
(seconds) or `clips`, and `unknown` as "not checked", never as green. Always show `for_a_person` as a
list to tick by eye. `measured_at: null`: offer `POST .../qa`. After `checks_failed`, approving takes a
second, explicit confirmation that sends `accept_failed_checks: true`.

**Library.** `GET .../library?kind&tag&q` lists own and shared items (`own: false`: only use, no changes).
"Use" is `POST .../library-assets`, which answers the project's asset, also the second time. "Insert
template": attach or choose a file for each of `slots`, call `.../template-edits`, let the person change
the texts, send the edits to `.../edits`. Before a paid job, `POST .../library/lookup` may save it.

**Pictures.** Show them only when `images.enabled` in `GET .../creative`. `POST .../images` answers
with a job; its result has `assets`. An unchanged request answers with the earlier job: show those
pictures, and offer "another one" with `again: true` and its price limit (`images.max_usd_each`).

**Narration.** Send the script to `POST .../narration` whenever it changes: `asset_id: null` marks what
is still to be spoken. After an upload with role `narration`, call `PUT .../narration`. Offer "speak the
missing ones" (`kind: narration`) only when `narration_enabled`. Show `missing_characters` as an estimate;
credits of the voice service are not known here.

**Media.** `GET .../media` says what is archived, whether more can be and why not. Archiving is
undone with `restore` until `delete_at`.

**Changes from MCP clients.** `scripts/studio_mcp.py` works in a person's name (docs/54), so a project can
change while it is open here. `revision_conflict` covers that.

**Approvals and edits.** Send `expect_approval` with every edit (`revisions`, `edits`, `patches`, `cuts`)
and every approval: the id of the active approval the person saw, or null when there was none. The
server compares it under the same lock as the revision, so an edit cannot end an approval that was
given a moment ago. Left out, nothing is compared and an edit ends whatever approval is active.

## Not there, so do not build a screen for it

- Speaking text with AI Awaaz from the server: no login for a server exists. Offer the upload.
- The voice service's credits, and playing or editing files of production folders outside Studio.
- TikTok, Facebook, LinkedIn.
- Editing a post after it was published, and deleting it from the platform.
- Creating brands: a brand is a database row made by a migration.

## Order that gives something usable early

1. Brands, project list, project page, player.
2. Import, title and caption, approval.
3. Accounts, schedule, publication status, calendar.
4. Cuts with a proxy, export.
5. Insights, reports, media, AI.
6. Native timeline editor, after comparing its picture with Studio's compositor.
