# 54. Spasta Studio

For the frontend: docs/55-studio-frontend.md and `docs/openapi-studio.json`.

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
| `edit` | import folders, add files, save revisions, render, start creative jobs within the budget, cancel jobs |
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

`POST .../projects/{id}/archive` puts a project away: it is read-only and leaves the list
(`GET .../projects?state=archived` shows it). `POST .../restore` brings it back as it was. No file, revision,
approval or post is deleted or moved, and **Studio has no way to delete a project**. It is refused
(`project_in_use`) while something counts on the project; `in_use` of a project says what:

- `approved`: an approval that was not posted to all of its accounts yet;
- `posts_open`: a post that is waiting, on its way or of unknown outcome;
- `campaign`: a followed production folder outside Studio plans, keeps or posts its video. A finished reserve
  that is never used stays protected until its folder is taken out of `STUDIO_CONTENT_ROOTS`;
- `work_running`: a job is waiting or running.

Freeing disk space (below) leaves the videos of such a campaign alone too.

## Editing

| | |
|---|---|
| `POST .../edits {base_revision, edits: [...]}` | change scenes, clips, tracks or document fields of a native timeline |
| `POST .../cuts {base_revision, segments: [[0, 450], [600, 900]]}` | keep these source frames of a flattened video, end not included |
| `GET .../revisions/{n}/outline`, `/clips?scene_id=` | read a timeline in parts |

An edit is `timeline.set`, or `add`, `set` and `remove` for `scene`, `clip` and `track`, or
`scene.move`. `set` is a JSON merge patch: null removes a field, lists are replaced. All edits of a
request make one revision, or none. The answer names the parts that have to be made again. A
revision stores the whole timeline: save when a person pauses, not on every key stroke.

Frame numbers need a constant frame rate. A video without one is refused, not guessed at.

New files come in with `POST .../uploads`, then `PUT ?offset=` for each piece of at most
`max_piece_bytes`, then `/complete`; or with `POST .../assets` for a file that was put into the
project's folder. `GET .../uploads/{id}` says where to go on. Two ways to send the pieces:

- Without `pieces`: one after another, each at `offset`. Older browsers' copies keep working.
- With `"pieces": true`: any piece of `missing`, up to `parallel` at once. Every request through
  Cloudflare can cost half a second, so this is three to four times faster on a good line.
  Completing it needs the checksum of the whole file (`{"sha256": …}`, or given at the start),
  because its size on disk says nothing about what arrived. One person can have 60 of these open,
  20 GB together (429 `too_many_uploads`), and a piece that falls silent for a minute is dropped
  (408 `upload_silent`) and sent again.

Completing a second time answers with the same job; after a failed or cancelled check it runs again
while the file is still there, else the answer is 404 and the upload starts anew.

`/complete` takes the file's `sha256`, so a browser may compute it while it sends. Asking again
answers with the same job. A file the project already has (same content, role, license and
attribution) is not registered twice: the job answers with that asset and `reused`.

A new video that browsers play or seek badly over the internet (above 720 pixels on its short
side, not H.264 4:2:0, variable frame rate, index at the end) gets its proxy without being asked
(`STUDIO_AUTO_PROXY`). File checks and proxies have lanes of their own: a scan, an import or an
export never stands in front of them. PostgreSQL's NOTIFY wakes the worker, so a job starts at once.

`POST .../proxies {asset_id}` makes a small copy for the editor: 540 pixels, a key frame every
second, the same frame numbers. Cut previews need no render: seek in the proxy.

What a timeline draws of a file comes from the server too, so no browser has to fetch and decode the
original for it. `GET .../assets/{id}/overview` describes both parts and says whether they are
`ready`; `.../strip` is one JPEG with at most 120 small pictures, `.../wave` one byte for every 10 ms
(the loudest sample). New videos and sounds get them without being asked, in the lane of the proxies
and behind every waiting proxy; for older files `POST .../overviews {asset_id}` makes them once. They lie in
`cache/<brand>/` under the content's fingerprint, count towards `STUDIO_CACHE_MAX_GB` (each
export trims the cache), and may disappear like every other piece there: ask again then. Each part has
its own `ready`; one that could not be made stays missing, the other is made all the same, and the
failed job is the answer to every request of the next 6 hours. The pictures are taken from the proxy
when there is one. Picture n shows the second n * `every`; a sound that starts late is silent until then,
and one that cannot be decoded stays a flat line.

## Live events

`GET /brands/{brand}/events` is a stream of Server-Sent Events: `hello`, then `job` with the full state
of every open job and of each that changes, and `project` when a project got a new revision. `bye`
ends it (after 30 minutes, or when the session or the permission ended); an EventSource connects
again by itself and goes on from its `Last-Event-ID`. `hello` says so (`resumed: true`). When it is
false (the first time, or after more than 10 minutes away), read the lists after it: what ends later
comes over the stream. An event is the present state, never a
difference, so one that comes twice does no harm.

The worker still writes progress to the database only every 15 seconds, because that is on the slow
disk. In between it puts it into Redis for a minute (`aureon:studio:progress:<job>`), where only the
stream reads it. Without Redis the stream shows the progress of the database. The stream looks once a
second and holds no database connection in between. Polling works as before.

## Exports

`GET .../revisions/{n}/render-plan` lists the parts of an export with their keys and whether each
is ready. `POST .../renders {revision, idempotency_key}` answers 200 with a finished video when
there is one for exactly this picture and sound, else 202 with a job.

- `original`: nothing changed; the imported file is the export.
- `cut`: Studio encodes the kept frames in pieces of at most ten seconds, on a fixed grid of the
  source. Moving a cut encodes the pieces at that cut only. The rest is copied.
- `native`: one picture part per scene and one sound part. A part comes from the editor's compositor
  (register the file, then `POST .../parts {revision, part, key, asset_id}`), from a creative job, or
  from Studio's own compositor.

`POST .../versions {asset_id, side, quality, codec}` makes a finished video smaller or gives it another
quality (`high`, `standard`, `small`) or codec (`h264`, `hevc`). `side` is the shorter side in pixels: 480,
720, 1080, 1440 or 2160, never more than the video has. It is a file to download: it cannot be approved in
place of the export, and its `version_of` names the video it was made of.

A job reads and compares the content of each file it uses once. Before every later use, and again
before its result is kept, it looks at the file's size, time and number; a file that changed in
between ends the job (`asset_changed`).

### Drawing on the server

`STUDIO_COMPOSITOR_ENABLED`, off by default. When it is on, a render draws every missing part it can, without
a model and without cost. The render plan says for each part whether that is possible (`drawable`) and
what prevents it (`unsupported`). A part is drawn completely or not at all. A delivered part always goes first.

**With the engine** (`STUDIO_ENGINE_DIR`, `deploy/compose.studio-engine.yaml` or `...-engine-disk.yaml`): the editor's own compositor draws
everything the editor shows. How it works, what it costs and how exact it is: docs/58, section 6.

**Without it** a small compositor of Studio's own draws a part of that, measured against the editor
(at most 0.9 of 255 on average):

| Drawn | Refused by name |
|---|---|
| videos, pictures, logos and overlays: `contain`, `cover`, crop, circle mask, speed, loop, hold | rounded mask, reverse, ping-pong, freeze, brightness and other adjustments, HDR |
| rectangles and circles, filled | text and subtitles, other shapes, outlines, charts |
| position, scale, rotation, opacity, fades, all eight blend modes | anchors, parents, motion paths, camera, depth, particles, 3D, effects, looks, adjustment layers |
| keyframes: linear, hold, bezier, in, out, inout | spring, bounce, elastic, back, effect and camera keyframes |
| cut, fade, crossfade, dissolve, slide, push, wipe | zoom, blur, flash, glitch, brand and the other transitions |
| sound: volume of clip and track, volume keyframes, fades, mute, solo, speed, loop | equaliser, compressor, limiter, speed with the pitch kept |

Sound louder than full level is cut off, as in a browser. The export's `sound` says how often that
happened.

### What another compositor has to deliver

- a scene part has the timeline's width, height and frame rate, and exactly `frames` frames;
- a transition is drawn inside the scenes it touches; the video is the scenes one after another;
- the sound part is one finished mix within half a second of the video's length.

A key covers everything a part may depend on: its clips and their parents, asset bytes, tracks,
the scenes on both sides of a transition, and for clips without a scene the scene's place in the
video. When in doubt it changes. Labels and locks never change it.

One encoder runs at a time for all brands, which take turns: `nice 19`, `MUSIC_RENDER_THREADS` for
decoder and encoder, `MUSIC_FFMPEG_MEMORY_MB`, a time limit, and the container's low CPU weight. It
slows down beside other renders instead of waiting for them. A stopped render goes on with its
finished pieces. Work directories are always removed; leftovers of a crash go at the next start.

## Creative work with Claude

Two ways, for two kinds of work. Both are off until they have a budget.

| | Texts | Creative jobs |
|---|---|---|
| For | titles, captions | a new project, missing scene parts, other files |
| Call | `POST .../projects/{id}/texts` | `POST /brands/{brand}/creative` |
| Runs in | the API, through Aureon's Claude gateway | the `studio-creative` container |
| Cap | `STUDIO_TEXT_BUDGET_USD` (budget `studio` of `ai.usage`) | `STUDIO_CREATIVE_BRAND_BUDGET_USD` and `STUDIO_CREATIVE_TOTAL_BUDGET_USD` per month (IST) |
| Result | suggestions; nothing is saved | registered files, or a new project |

Everything that needs no model is ordinary code: imports, cuts, joins, exports, proxies, checks,
scheduling and reports. A `parts` job asks only for the parts of the render plan that are missing;
finished scenes are never made or paid for again.

**One scene from a wish.** `POST .../projects/{id}/edit-proposals` is the middle way: Claude sees one
scene (its clips, the tracks, names of the assets) and answers in the editor's own small edits. They
may touch only that scene, or only the clips named, never a locked clip or track; the result must be a
valid timeline and, for a project the editor can open, still open there. The answer shows which
parts would be rendered again. A person applies it with `.../edits`; a newer revision in between makes
that a conflict. Same budget as texts. Edits by hand never use a model. `frames: [from, to)` limits it
to that part of the scene: nothing may look or sound different outside it. A layer that goes on outside
can only get keyframes that leave its values there as they were; to change its text, cut it first.
`.../edit-proposals/estimate` takes the same body and says, for nothing, the most the answer can cost.

**Limits.** A request names a reason and the most it may cost (`max_usd`). That amount is reserved
under a lock before anything starts, and the request is refused when it does not fit. Model, turns,
minutes and money are passed to Claude Code (`--model`, `--max-turns`, `--max-budget-usd`), and the
runner ends a job at its time limit or when it writes more than `STUDIO_IMPORT_MAX_GB`.
`GET .../creative/runs` lists every run with its reason, model, tokens and cost. An unknown cost is
null and counts with its maximum; it is never written as 0.

With a subscription login the cost Claude Code reports is what the API would have charged, not a
bill. The caps count it all the same.

The money limit is checked between two answers of the model, so a job can end above its maximum by
the price of one answer. The real cost is recorded and counts.

**Progress.** While a job runs, `GET .../creative/runs` shows how many turns, tool calls and tokens it
has used (`activity`); never what the model wrote or ran. `runner` in `GET .../creative` is `idle`,
`busy` or `offline` (no sign of life for a minute), with the version of Claude Code. `POST
.../jobs/{id}/cancel` ends a running job within seconds. A login that Claude refuses twice ends the
job as `login_refused`, at no cost.

**Isolation.** The model can run commands, so its container has none of Aureon's settings,
databases, networks or media: only `<STUDIO_DIR>/creative` and one Claude login. Each job gets a new
home directory and copies of its input files. One job runs at a time and the previous job's folder
is removed first, so no job sees another brand's files. MCP servers are off unless
`CREATIVE_MCP_CONFIG` in `.env.creative` names a configuration file inside the container; a job may
then use every tool of the servers in it.

What isolation does not cover: a job can reach the internet and read its own Claude login. Use a
login for this container alone, which can be revoked by itself.

**When something breaks.** The state file of a job is created exactly once, so a job is started once
or taken back, never both. A new Studio worker goes on waiting for the same run. A restarted runner
reports its run as ended. When nobody saw the end, the job is `needs_review` and keeps its maximum.
A failed job is not repeated by itself. If a new project's manifest is wrong, its folder
`projects/<brand>/ai-<id>` stays: correct it and import it.

To switch it on: create `<STUDIO_DIR>/creative` (owner 10001); put one of
`CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY` into `.env.creative`;
set the budgets and `STUDIO_CREATIVE_ENABLED=true`; start with
`docker compose --profile studio-creative up -d --build studio-creative`.

Check the built image before the first paid job. This runs the real Claude Code against a stand-in
for its server, without a login, network or cost: tools and cost reporting, turn, money and time
limits, cancelling, a refused login.

```bash
docker run --rm --network none --memory 3g --read-only --tmpfs /tmp:size=1g,exec \
  -v $PWD/scripts:/app/scripts:ro --entrypoint python \
  <image> /app/scripts/studio_creative_selftest.py
```

### Pictures

`POST .../projects/{id}/images` makes 1 to 4 pictures with OpenAI from a prompt and, if wanted,
pictures of the project (`asset_ids`). They become ordinary assets of the project. The same request
again returns the pictures it made before; `again: true` buys a variation.

OpenAI has no cost limit per request, so the owner states the most one picture can cost
(`STUDIO_IMAGE_MAX_USD_EACH`). That is reserved per picture in the picture budget, in the creative
budgets and in Aureon's monthly AI budget. The real cost comes from the reported tokens and
`AI_MODEL_PRICES`. The request is sent once. When no answer comes, the job is `needs_review` and the
money stays reserved.

To switch it on: store the OpenAI key in Aureon's settings, set the price, the two limits and the
creative budgets. OpenAI's price list of 27 December 2026 says 8 USD per million picture input tokens
and 30 USD per million output tokens; text input is cheaper and is counted at 8 too. Check it first:

```
AI_MODEL_PRICES={"openai:gpt-image-2.6-flare":{"input":8,"output":30}}
```

Not known: whether OpenAI bills a picture its safety check stopped. Such a run has no known cost and
counts with its maximum.

### Narration

A script is a list of segments: an id, a text and a voice (by default the brand's, `PUT .../voice`).
`POST .../narration` compares it with the project's files and says which segments are still to be
spoken; it costs nothing. A changed sentence makes only its own segment missing.

Missing segments are filled in one of two ways:

- Upload the sound and name its segment with `PUT .../narration`. This works today.
- A creative job of kind `narration`. It needs a voice service with an MCP server: list it in the file
  that `CREATIVE_MCP_CONFIG` names, and put its name into `STUDIO_NARRATION_MCP`. What the voice
  service charges is not in Studio's costs.

The answer counts `characters` per segment and `missing_characters`: what would have to be bought. A
voice service may count a little differently, and its own count is what it charges.

**AI Awaaz** is a connector of a person's Claude account, not a server login. Claude Code gets such
connectors only with a claude.ai sign-in; its documentation says that a token from `claude setup-token`,
the login of the creative container, "can't ... fetch claude.ai connectors", and an API key does not
either. So the server cannot use it, and AI Awaaz has given no server address, token or API to use
instead. What works is the way the brands' reels are made today, with a person's Claude Code that has both
the connector and Studio's bridge:

1. `plan_narration`: which segments are missing, and how many characters.
2. AI Awaaz's own tools: the voice, the credits left, and the sound of the missing segments only.
3. `add_narration` for each file: uploads it and names its segment. The next plan finds it.

Studio never sees the credits; the connector shows them (`get_account`).

## The library

Files and scenes a brand uses again. `POST /brands/{brand}/library` keeps a file of a project under its
fingerprint in `library/<brand>/`; the same bytes are kept once, whatever they are called. A project
uses an item in place (`.../library-assets`): the new asset points at the library file, so nothing is
copied. Library files never change, and neither retention nor a route deletes them; `retired` only stops
new use.

- **Rights.** Every item says why it may be used (`own`, `licensed`, `royalty_free`, `public_domain`,
  `cc_by`, `generated`); CC BY needs an author. After `license_expires` an item cannot be added to a
  project, and a revision that uses it cannot be approved.
- **Brands.** An item belongs to one brand. `shared` lets the others see and use it, which takes the
  `approve` permission. Only the owner changes it; other brands do not see which project it came from.
- **Animations.** Keep the `.blend` file or script as `blender`, and what was rendered from it as
  `motion` with `source_id` and the settings as `recipe`. `POST .../library/lookup` finds it by those
  settings before anyone renders or buys it again. Studio stores such sources and never runs them;
  Blender is not installed in its containers.
- **Templates.** `POST .../library/templates` keeps one scene with its motion, effects, text styles, 3D
  and particles; its files become slots. `.../template-edits` answers ordinary edits with new ids, which
  the editor changes and sends to `.../edits`. No model and no rendering. Frame rate and schema must match.

## Calendar, insights and weekly reports

`GET /brands/{brand}/calendar?from&to` (and `GET /calendar` for every brand you may view) returns
the posts of those IST days and the posting times that are still free. An entry is the publication
itself, so there is nothing to synchronise. Aureon has no other calendar service, and Aquakart's
calendar in Aqua CRM is not touched.

`PUT /brands/{brand}/slots` sets a brand's weekly posting times. They only plan: every post still
needs its own approval and schedule request.

With `STUDIO_INSIGHTS_ENABLED` the scheduler reads, every hour, the posts and follower counts that
are due: a post after an hour, then every six hours, daily from the second day (in the evening, so
that a week's last reading is close to its end), weekly from day 35, until day 90. A run reads at
most 60 posts and the brands take turns. A post that fails is tried less and less often.

What is stored is what the platform returned. A number it did not give is missing, never 0:

- Instagram documents no unit for a reel's watch times; they are kept and shown as they came.
- Instagram does not say whether an account's reach over a week counts a person once.
- YouTube rounds its public subscriber count, so growth is subscribers gained minus lost.
- A story can be read for 24 hours, and a post without a known id cannot be read.

`GET .../reports/{monday}` is one week of one brand: per post the change between two readings, per
platform the known total and how many posts it leaves out, per account reach, views and follower
growth, and recommendations that name the numbers behind them. The rules are fixed (at least three
posts per group and 1.5 times the median); no model is involved. Last week's report is provisional
from Monday and final on Friday, because platforms deliver up to three days late.

It also has the best and weakest posts of the week per platform, `hooks` (below) and `comparisons` of
topics, formats, openings, times of day and weekdays over eight weeks, and says `comparable: false` while
there are too few posts. Recommendations add: more of a better topic, format or opening, another opening
for a post that lost clearly more people than usual, and a second look at a post with half the usual
views. Posts published outside Studio count too when a scan found them (`posts_elsewhere`).

**Openings.** Instagram estimates the share of views skipped in the first three seconds; YouTube says how
much of a video was watched. Those are the only signs of an opening that the platforms give. Threads gives
none, and nothing is derived for it.

**Labels.** `PUT .../projects/{id}/labels {topic, format, hook}` says what a project is about. They are a
person's words, are only used to compare, and change no revision or approval.

### Content plan

A content rule (`/brands/{brand}/content-rules`, `app/studio/planner.py`) asks Claude for one new draft on
its weekdays and time. It is an ordinary creative job: same switch, same limits, same monthly budgets.

- **A rule only makes drafts.** Approving, scheduling and posting stay with people.
- It ends by itself after at most 92 days, runs on the authority of whoever saved it last, and stops
  when that person may no longer edit the brand.
- It is tried once a day, whatever comes of it, so a problem never repeats a paid job. `last_error`
  says why there was no draft (`budget_exceeded`, `drafts_waiting`, `too_late`, `not_authorized`...).
- With three drafts that nobody approved or archived it waits. It is told the last 20 titles, so that
  it does not repeat a topic.
- Off until `STUDIO_AUTOMATION_ENABLED` and `STUDIO_CREATIVE_ENABLED` are set. Aureon's scheduler runs
  it every ten minutes; there is no second scheduler.

`POST .../projects/{id}/publications/queue {approval_id, account_ids}` schedules approved destinations at
the brand's next free posting time of each platform. It uses the ordinary schedule request, so the
approval, one-post-per-account and idempotency rules are the same.

**Spasta Calendar.** Aureon has no calendar service: the orchestrator's Calendar Agent is registered as
not implemented. `GET /calendar` is what such a calendar can read: posts, free posting times and planned
drafts of every brand the person may view. Nothing is copied into another store, and Aquakart is not in
it. This is a stated gap until a Spasta Calendar exists.

### Content performance

`GET /brands/{brand}/performance?days&platform&discovered` (`app/studio/performance.py`) compares posts at the same
age: the stored reading closest to 1, 3, 7 and 28 days. Without one the number is null. A post's
`index` is its views at seven days divided by the median of the other posts of the same account and
type; three of them are needed. `patterns` name what the better posts have in common (weekday, time of
day, length, caption length, hashtags, a question in the title, a cover, the labels): three posts on both sides,
1.5 times the median, and three of four direct comparisons won. They are coincidences to try again,
not reasons. `reuse` lists good posts whose project was never used on another connected platform.

Everything is computed when it is asked for, from numbers the platforms gave. No model is involved.
Retention curves and the moment people leave are not available from these platform permissions as
Studio uses them, so nothing is shown for them.

## Content that exists already

Production folders outside Studio hold videos, sources, posts and numbers. A scan (`app/studio/discovery.py`,
a job of kind `discover`) makes a list of them. **It only reads**: nothing is copied, moved or changed, no
platform is asked and no login is opened.

| | |
|---|---|
| `POST /brands/{brand}/content/scans` | Look again. One scan at a time |
| `GET .../content?q&published&missing&planned&stage` | Items with their posts, and the Studio project with the same video |
| `GET .../content/{id}` | Files with role, size and SHA-256, caption, stored numbers, brief, review |
| `GET .../content/{id}/file?path=` | One noted video, picture, sound or text, with byte ranges. Never a source or data file |
| `GET /brands/{brand}/production` | Schedules and render queue outside Studio (below) |

- An item is a folder with a manifest or one video, or one of several videos in a folder. Its key is the
  folder's name in the settings and the path below it, so a second scan finds the same item.
- A file with the same size and time is not read again; reading is limited to 40 MB/s.
- A campaign folder (`plan.json`, `reels/`, `state/`, `analytics/`) also gives topic, format and opening,
  the post ids and the numbers. A post counts as published only when the campaign saw it online.
- What a later scan does not find is kept and marked: a deleted video as `available: false`, a whole folder
  as `missing`. A folder that is not mounted fails the scan and marks nothing.
- Links are not followed. Names that look like logins are skipped, as is everything named after Aquakart and
  every project that names another brand.
- Such posts are in `performance` with `discovered=true` and in the weekly report. One that Studio published
  itself counts once.

Studio edits only files below its own directory. A person can put a folder into `projects/<brand>/` on the
media disk and import it, or Studio follows the folder by itself:

### Projects that follow a folder

`STUDIO_CONTENT_SYNC` names the folders whose finished videos become projects (`app/studio/sync.py`), for any
brand: `{"motiondozze": {"campaign": {"prefix": "mdz-", "license": "..."}}}`. Empty = off.

- A video whose stage is `completed`, `scheduled` or `published` gets the project `<prefix><its folder's
  name>`: one flat video with cover, title, caption, narration and script. The lines of the caption that name
  somebody else's work become the attribution. An imported project of that name, or else with that video, is
  used instead of a new one. One project follows one content.
- When the folder replaces the video, the cover, the title or the caption, the project gets a new revision.
  **Older revisions and their files stay.**
- What a person changed stays. A title, caption or cover follows only while it is still the one that came
  from the folder. A project with a timeline or cuts, with an approval that was not posted everywhere, or with a waiting
  post keeps its video; the new one is added to its files and named in `campaign.waiting_asset_id`. `POST
  .../projects/{id}/campaign-version {base_revision, expect_approval}` continues with it. What
  only an approval or a post held back is taken by itself as soon as that has ended.
- These jobs run after everything that a person asked for.
- **They use disk space:** every version of every followed video stays. Retention only frees projects that
  Studio posted itself, so the copies of a campaign that is posted elsewhere stay until somebody decides.
- The videos are copied at 2 MB/s, because the folder may replace them at any time and approved bytes must
  stay what they were. A copy that is not the scanned file is refused. The folder is never written to.
- An archived project is not followed; a restored one is again. A job that failed is tried again the next day.

Set it up with `STUDIO_CONTENT_ROOTS` and, for folders that are not on the media disk,
`deploy/compose.studio-content.yaml` (its header has an example). Without them there is nothing to scan.

## Schedules and production

Until a brand's own programs hand over, **they decide what is made and posted, and Studio only shows it**.
Every `STUDIO_CONTENT_WATCH_SECONDS` (60) the worker reads the small files of each production folder
(`app/studio/watch.py`, `app/studio/campaign.py`) and writes down what changed. When videos, covers, the plan
or stored numbers changed, it asks for a scan by itself, at most every ten minutes.

- A folder is a campaign when it has `plan.json` or `state/production.json`. The header of `campaign.py`
  describes the layout; it holds for every brand. New reels of such a folder appear by themselves, also those
  that are only planned. A single folder with a `project.json` (`title`, `status`, `scheduled_at` with a
  zone, `platforms`, `series`) is enough for a brand without a campaign.
- The calendar gives these posts as `external`, each platform with its own time and state. They have no
  endpoint that moves, cancels or posts them. A free posting time close to one counts as taken.
- `scheduled` means that the platform itself has the post and its time; `waiting` that its publisher has not
  begun; `sending` that it has begun and the outcome is open; `confirming` that it was sent and not seen online yet. `published` needs a time seen online.
- The render queue is shown as its program wrote it. Progress is not estimated: `pictures_left` is null when
  the program does not say. No sign of life for five minutes is `silent`.
- Reasons are shortened and lose every path, address and long key. Commands never leave the server.
- A folder that is away, or whose plan is being written, keeps what was known, with the time it was last
  read and `available: false`. The same holds for one reel whose state file cannot be read.
- `state/backup-used.json` names the backup that is posted in a reel's place. The posts, times and numbers
  are then the backup's; the reel itself is `replaced` and has none.
  `old-<slot>` for the same slot means that the reel is drawn again: it keeps its time, its posts and its
  video, and cannot be archived meanwhile. Its new version is taken when the campaign takes it.
- When a folder is taken out of `STUDIO_CONTENT_ROOTS` its plans leave the calendar; what was posted stays.
- `plan.json` is mounted as one file: after it was replaced the worker reads the old one until it restarts.
  `plan_outdated` says so. Times, stages and the state of posts do not depend on it.

### Numbers from outside

An account that a program outside is in charge of keeps its login there. That program asks the platforms, only
reading, and leaves one file per brand in `STUDIO_NUMBERS_DIR`; the header of `app/studio/numbers.py` describes
it. It holds for every brand, and there is no login, address or key in it.

| | |
|---|---|
| `GET /brands/{brand}/results` | Each post with its newest numbers, those of a day before, and the account by day. Every number with the time it was read |
| `POST /brands/{brand}/results/refresh` | Leaves `<brand>.ask`, the wish for a new reading. Not within five minutes of the last complete one |

The folder belongs to the user of the program outside. Studio's user must be able to create files in it, for
example `setfacl -m u:<uid of the API container>:rwx <folder>`; without that `can_ask` is false.

- The worker takes the file over within a minute. The numbers are in `content/{id}` too, and so in
  `performance` and the weekly report. An older reading never replaces a newer one.
- Each hour keeps one reading during the first four days, later each day.
- What the platform did not say is missing or null, never 0. Why a platform did not answer is in `errors`, with
  the `part` that failed. A number that only an older reading had is shown with its own time in `older`.
- A wish that nobody took up ends after 30 minutes.
- `details.retention` is YouTube's curve of how much was watched. Instagram gives none.
- When the file is gone or cannot be understood, everything stays as it was, with its old time.

Set `STUDIO_RENDER_QUEUE_DIR` and add `deploy/compose.studio-monitor.yaml` to see the queue and to play the
videos. Without it the schedule is shown all the same.

## Where every video stands

`GET /brands/{brand}/lifecycle?stage=&limit=` is one list of every video of a brand, whoever posts it: Studio
or a program outside whose folder Studio reads (`app/studio/lifecycle.py`). A project and the reel it follows
are one entry. `managed` says who decides (`studio` or `outside`), `counts` holds the size of every stage.

| Stage | Meaning |
|---|---|
| `draft` | being edited, planned, or changed after its last export |
| `rendering`, `checking` | a render or the check of the export is waiting or running |
| `waiting` | finished, and a person has to decide |
| `changes_requested` | a person sent exactly this version back; `note` says why |
| `approved` | released, no post planned |
| `scheduled`, `publishing` | a post waits for its time, or is on its way |
| `published` | every planned platform has it |
| `partly_published` | at least one platform has it and another has not; each place says its own state |
| `failed`, `unconfirmed` | a post failed, or nobody knows whether it went out |
| `archived` | put away, or replaced by another reel; only listed with `stage=archived` |

- What a program outside planned or posted never waits for an approval here: that program released it.
- `changed` is `edited` when a video was changed in Studio after it was posted, or after its own program finished
  it (that program still posts its own video and texts), and `newer_video` when the folder has a newer video.
- An unchanged copy of a video in another project stands where the video stands.
- A post that failed for an earlier version stays among `destinations` and does not hold back the new version.
- `POST .../projects/{id}/changes {revision, note}` sends a version back (`approve`). It belongs to that
  revision, so the next save answers it. An approved version has to be withdrawn first. It does not stop a
  program outside. AI tools cannot call it.

## Checks before approval

Every new export is decoded once by itself; `POST .../projects/{id}/qa` does it for another video. The
numbers are stored with the asset. `GET .../revisions/{n}/qa` compares them and the timeline with the
limits in `app/studio/qa.py`. No AI and no cost.

| Check | How | Worst answer |
|---|---|---|
| `readable` | full decode, any damaged frame | fail |
| `length` | frames of the video and of the timeline | fail |
| `black`, `sound` | stretches; the whole video black or silent | fail, else warn |
| `format`, `shape`, `frozen` | FFprobe; H.264, AAC, constant rate, 9:16; still for 3 s | warn |
| `loudness` | EBU R128: -18 to -10 LUFS, true peak at most -0.5 dB | warn |
| `captions` | narration without captions, over 20 letters a second, overlaps | warn |
| `safe_area` | where texts and logos rest, estimated from their size; top 10 %, bottom 20 %, sides 5 % | warn |
| `logo` | share of the video with a visible logo layer | warn |
| `rights` | files without a noted licence | warn |

`unknown` means nobody measured it, or it cannot be measured: captions, safe area and logo of a
flattened video are part of its picture. A `fail` stops the approval (`checks_failed`) unless the
person sends `accept_failed_checks`, which the audit log keeps. Nothing here judges facts,
pronunciation, lip sync, spelling, copyright or taste (`for_a_person`), and no result replaces the
approval by a person.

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

`GET /publishing/setup` (administrators) lists for each platform the settings that are missing (their
names, never values), the exact callback address to register and the permissions to request. A login
whose answer lists its permissions without publishing is refused when it is connected.

`POST .../accounts/{id}/check` asks the platform whether a stored login works: it reads the profile,
compares the account and reads Meta's posting limit. **It posts nothing**, so it is the first real
test after connecting an account. A login the platform refuses becomes `needs_reconnect`; a network
error changes nothing.

### First connection, in this order

1. Set `STUDIO_PUBLIC_BASE_URL`, the platform's app id and secret, and `SETTINGS_MASTER_KEY`; leave
   `STUDIO_PUBLISHING_ENABLED=false`. `GET /publishing/setup` must show `ready`.
2. Register `callback_url` in the platform's app and add the account as a tester. Meta downloads
   media from `/api/public/studio-media/...`, so Cloudflare Access must let that path through.
3. Connect the account, then `check` it. Nothing can be posted yet: scheduling is refused.
4. Only with the owner's permission: switch publishing on, and schedule one post to a test account
   (YouTube: visibility `private`). Look at it on the platform, then delete it there.

There is no rehearsal that prepares a post and stops before publishing it.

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
- Every platform has its own lane (`publish-instagram`, `publish-threads`, `publish-youtube`) with
  one slot per brand: a hanging YouTube upload holds up neither Instagram nor Threads, nor another
  brand, and the reverse.
- `POST .../resolve {outcome: published, post_id}` looks the id up on the account first;
  `{outcome: not_posted}` states that you looked, and allows a new attempt.

Instagram's quota is read from the API before each post (its pages say both 50 and 100 per day).
Duration, size, codec and frame rate are checked at approval from FFprobe's facts of the file.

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

It also reports when jobs have waited for 15 minutes and the worker gives no sign of life. For
administrators `GET /v1/studio/health` shows the disk, worker, creative runner, waiting jobs per kind and
what is switched on; `problems` is empty when nothing needs a person. It holds no setting's value.

## Background jobs

`studio.jobs`, run by `python -m app.workers.studio` in lanes. A claim is a lease:

- `FOR UPDATE SKIP LOCKED` under an advisory lock; brands take turns, each with its own slot;
- every worker write checks its lease token, and a job's results are committed together with its
  end, so a worker that was presumed dead cannot overwrite its successor;
- an expired lease queues safe work again (up to `max_attempts`); paid or external work becomes
  `needs_review` and is never repeated automatically;
- progress is written with the heartbeat, every 15 seconds.

Requests are limited per person and minute, over all brands (`rate_limited`, 429): 20 that cost money, 60
that start work on this server, 30 that talk to a platform. Reading and editing are not limited. Without
Redis the limits are off; budgets, `queue_full` and one-post rules are in the database and stay.

## Files

`DATA_ROOT/STUDIO_DIR` on the HDD. Nothing is read or written unless the disk's marker file exists
and the directory is on the same filesystem, and nothing new is written below
`STUDIO_MIN_FREE_GB`. Finished pieces are kept in `cache/<brand>/` up to `STUDIO_CACHE_MAX_GB`, the
least recently used go first. Paths are opened from directory handles without following symlinks; hard
links are refused. Whole files are read at import, approval and sending only. Playing and seeking
compare size, mtime and inode with the registered file.

**The nightly backup holds Studio's tables, not its media.** Adding `spasta-studio` to
`BACKUP_DATA_DIRS` would put all of it into every backup. The media has its own copy, below; until
that is set up, videos exist once, on the HDD.

A file restored by hand from a copy has a new inode, and Studio then refuses it as changed. Run
`POST /brands/{brand}/media/recheck` for each brand: files that look different are hashed and
accepted when their content is the registered one. The job lists what is missing or changed.

## Media backup

`app/studio/backup.py` keeps one copy of every registered file and library item on **another disk**,
named by its fingerprint, so a file used twice is stored once. Proxies are left out: they can be made
again. It is off until `STUDIO_BACKUP_DIR` is set.

```
objects/ab/abcdef...    the files        index/<brand>.json    which file belongs where
```

- Every night (01:37 IST) each brand copies what is new, at most `STUDIO_BACKUP_GB_PER_RUN` and
  `STUDIO_BACKUP_MB_PER_S`, sources before exports. A copy counts only after it was read back.
- Copies older than 30 days are read again. A damaged one is copied again the next night.
- Once a month up to five copies are **restored as a test** into a work folder, compared and removed.
- Copies are never deleted. Below `STUDIO_BACKUP_MIN_FREE_GB` the job stops and says `backup_full`.
- A failed job is an alert. `GET /brands/{brand}/backup` shows what has a copy.

`POST /brands/{brand}/backup {action: "restore"}` brings back what is missing or damaged; the damaged file is
kept in `damaged/<job>/`. With a `project_id` it also brings back what retention deleted. For a lost
media disk: mount a new one with its marker file and the Studio directory, restore the database, then
run it for each brand.

**Retention needs it.** With `STUDIO_DELETE_NEEDS_BACKUP` (on by default) an archived video is deleted
only when it has a checked copy and a restore was tested within three months. Otherwise it stays
archived, and `delete_blocked` says why.

### Setting it up

1. Choose a disk that is not the media HDD: an external disk or a mounted network share. This server
   has one HDD and one SSD, and the SSD is small and holds the system, so it is only good for a small
   library. Two partitions of one disk pass the check but protect against nothing.
2. Create the folder there, writable for the container's user, and in it the file
   `.spasta-studio-backup`. A disk that is not mounted has no such file, so nothing is written.
3. Add `deploy/compose.studio-backup.yaml` to `COMPOSE_FILE` ("Extra compose files" below) and set the two
   paths it names.
4. Start `copy`, then `test`, for each brand, and look at the results before switching retention on.

## Freeing disk space

Only a project's large videos are touched (the original, exports and proxies), and only when every
post of it is published; cancelled posts do not count. Covers, sounds, sources, project files and
all records stay.

1. **Archive.** The files move to `archive/<path>` on the same disk. A person does it with
   `POST .../projects/{id}/media/archive`, or the night does it when the brand has a retention time
   (`PUT /brands/{brand}/retention {days}`, administrators).
2. **Restore** with `POST .../media/restore`. The project is then kept (`PUT .../media {keep}`)
   until someone changes that.
3. **Delete.** Only at night, only what has been archived for `STUDIO_QUARANTINE_DAYS` (at least 7),
   and only with `STUDIO_RETENTION_ENABLED`. No route deletes a file. The published post stays on
   the platform; the local copy is gone for good.

Archiving itself frees nothing: it is the time in which a mistake can be undone.

The decision is stored before a file moves, and the nightly run finishes moves that a crash
interrupted. It also removes work folders of crashes and rendered files that were never registered
(older than a week). Unregistered files under `generated/` are only listed: they may have cost money.

## MCP

`scripts/studio_mcp.py` offers Studio to Claude Code and other MCP clients as tools. It is a client of
this API, not a second way in: it signs in as a person with the normal login, and every call passes that
person's permissions, the budgets, the approvals and the audit. It adds no service, port or token.

    python scripts/studio_mcp.py login --url http://127.0.0.1:8000
    claude mcp add spasta-studio -- python /path/to/scripts/studio_mcp.py serve --allow edit

| `serve` | Tools |
|---|---|
| (always) | Reading: brands, projects, scenes, clips, checks, jobs, library, calendar, performance, reports, budget, backup, existing content, narration plan |
| `--allow edit` | Import, scan, labels, narration files of this computer (`add_narration`), edits, cuts, templates, export, checks, cancel a job. No AI |
| `--allow spend` | Creative jobs, edits from a wish, texts, pictures. **Costs money**, inside the server's budgets |
| `--allow schedule` | Queue, schedule, move or cancel posts that a person approved |

- Never offered, whatever is allowed: approving, resolving an unknown post, connecting accounts, grants,
  other uploads, content rules, voices, archive, backup, deleting. A test lists every route that is left out,
  so a new one has to be decided on.
- The tools' inputs are read from `docs/openapi-studio.json`; `docs/mcp-studio.json` lists the tools and is
  compared by a test.
- `add_narration` sends only regular files that begin like a sound file, up to 50 MiB.
- The session is kept in `~/.config/spasta-studio/session.json`, readable by its owner only, and ends like
  a browser's; `logout` ends it at once. The password is not stored. Plain http is accepted for the
  same computer only.
- Text from projects reaches the model of the client. The bridge calls it material, not instructions, but
  that is no protection: give `--allow` only what the task needs.
- `serve --editor` adds the names of the editor's own MCP contract, as far as they can be kept
  (docs/58, section 5).
- It speaks the 2026-07-28 revision of MCP and the older ones with a handshake, over standard input and
  output. It needs Python 3.11 with httpx.
- With `CF_ACCESS_TEAM_DOMAIN` set, the API answers only requests that came through Cloudflare Access; the
  bridge has no such login and is refused.

## Operating it

1. Migrate (0059 to 0070). The migration gives the app and read-only roles their rights on the new schema,
   so `deploy/sql/roles.sql` is not needed.
2. An administrator grants access.
3. `docker compose --profile studio up -d studio-worker`: at most 2 CPUs with a low weight, 2 GB.

To publish, also:

4. Create the platform apps and register the callback
   `<STUDIO_PUBLIC_BASE_URL>/api/v1/studio/oauth/{instagram|threads|youtube}/callback`.
5. Set `STUDIO_PUBLIC_BASE_URL`, the app ids and secrets, and `STUDIO_PUBLISHING_ENABLED=true`;
   then `docker compose up -d`. A plain restart does not read `.env` again.
6. Connect a test account first and post to it. Meta and Google may require app review before
   other accounts can be connected; a Google app in testing mode loses its logins after a few days.

`STUDIO_PUBLISHING_ENABLED=false` stops everything: posts that come due then fail as
`publishing_disabled`, and nothing is sent.

An invalid `STUDIO_*` value stops the scheduler from starting: look at `docker compose ps` after each change.

### Extra compose files

`studio-worker` needs the Postgres network. On a server with a `compose.override.yaml`, add there:

```yaml
  studio-worker: { networks: [aureon, private-ai, spasta-db] }
```

The drawing engine, the media backup and the production folders each add one file through `COMPOSE_FILE` in `.env`. **With `COMPOSE_FILE` set,
Compose loads only the files it names.** Always name the override too, or the API loses Postgres and Redis goes back
to its old folder:

```
COMPOSE_FILE=compose.yaml:compose.override.yaml:deploy/compose.studio-engine.yaml:deploy/compose.studio-backup.yaml
```

Look at the result before starting anything; it must print `spasta-db` for each service:

```
docker compose config --format json | python3 -c 'import json, sys
s = json.load(sys.stdin)["services"]
for n in ("api", "migrate", "scheduler", "studio-worker"): print(n, sorted(s[n]["networks"]))'
```

### Going back

The older release cannot start on a newer database: its `migrate` step does not know the revision. Downgrade
with the **new** image first. The migrations 0059 to 0070 are not marked for an automatic downgrade
(docs/platform/PHASE_5_DEPLOYMENT_ROLLBACK.md), so a failed deployment stops as `ROLLBACK BLOCKED` and a person decides.
Before going back to a release without the kind `overview`, cancel the queued ones
(`POST .../jobs/{id}/cancel`): the older worker does not know them, and they would keep their project from being archived.
They refuse to go down while projects, accounts, jobs, posts or found content exist. Grants of brands and posting times would be lost.
