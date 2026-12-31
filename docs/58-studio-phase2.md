# 58. Spasta Studio and the Phase 2 editor

How the backend fits the frontend of Phase 2 (`spasta-studio-phase2.zip`, SHA-256
`35d33a8cf3d3b706d538715d8afa69ab35f2aeb2b69206be7c853324123aa9af`). That source was the reference for
everything here and was not changed. Tests compare Studio with answers the editor's own code gave
(`tests/fixtures/studio_phase2/`); `tests/test_studio_map.py` checks the tables below against the editor's
interfaces and against the API.

## 1. Documents

| | |
|---|---|
| Timeline schemas | 3, 4 and 5. Each is checked by its own rules and stored as it came; nothing is upgraded silently |
| Schema 5 adds | `compositions`, scene `meta` (role, script, sources, notes, files, lock), `hashtags`, `coverAssetId`, `origin` |
| A new project | `POST /brands/{brand}/projects` with a title, or with a schema 5 timeline: the editor's first save |
| Hashtags | belong to the text of the post: caption, empty line, hashtags. An approval holds that text |
| Cover | `coverAssetId` names a file of the project; it becomes the revision's cover |
| A locked scene | `409 scene_locked` for a change of its content, whoever asks; unlocking is a change of its own |
| `origin` | where a scene came from. The hashes in it are never trusted: Studio computes its own |

Rules that are stricter than in the editor: an unknown field and a path such as `a//x.mp4` are refused,
where the editor drops or accepts them silently.

### Speed, backwards footage and pan

Optional additions to schema 5; a document without them keeps its hashes. Parts that the engine drew are named by
its page too, so a new version of it draws them once more at the next export; finished videos stay as they are.

- keyframes of `speed` (0.25 to 4): the speed counts in the middle of each frame, and the sums are the
  place in the file. `app/studio/footage.py` does what the editor's `frames.ts` does; the test compares
  them on clips the editor worked out (`footage.json`). A project may change speed over at most
  200,000 frames (almost two hours at 30 fps), because each of them has to be worked out.
- clip `keepPitch`: sound at another speed that does not sound higher or lower. Only the engine can do it.
- text fonts Montserrat, Anton, Baloo Tammudu 2 and Ramabhadra, all part of the engine's page.
- effect `keywords`.
- clip `reverse`: `sourceIn` is the later end, up to 2 ms past the end of the file.
- track `pan`, -1 to 1.
- effects `colorWheels`, `curves`, `keyer` and `shapeMask`; since editor 1.15.0 `whiteBalance`, `tones`, `hueBands`, `tilt` and `outline`; adjustment layers have a strength.

FFmpeg reads videos forwards. For backwards footage the engine reads a block (96 MB of pictures, 11 in
1080 × 1920, shared when several clips run backwards) and hands it out from its end, so a new start is needed
only once per block. In 4K, or when each picture lies more than a block before the last, every picture needs a
start of its own: right, but slow.

Only the editor's own engine draws and mixes them. The simple compositor refuses each by name.

### Files of a project made in the browser

A timeline may only name files the project has on the server. So: create the project without them (or
`{title, aspect, fps}`), upload each file, put the asset IDs of the answers into the timeline, and save it.
The editor's own IDs (`asset_...`) mean nothing to the server.

### The sound of a video

The editor detaches it without making a file: a clip on a sound track (`sfx`, `voiceover`, `music`) names the
video's own asset, and the video's clip has `volume: 0`. Both play from the same source times, so they stay
together. Such a clip is accepted wherever an audio file is, if the video has sound.

### A project from Claude

A folder is imported in one of two forms; the job tells them apart.

- `manifest.json`: Studio's own form. Claude's creative jobs deliver `editable-v2` (schema 5 with roles,
  scripts, sources, hashtags and a cover). `editable-v1` (schema 4) is still accepted.
- `claude-project.json`: the editor's `spasta.claude-project` version 1. It is checked by the editor's
  rules and becomes the project the editor's importer would make (`app/studio/claude_project.py`):
  scenes with video, narration and text, captions, music, effects, and the finished video as original.
  What is missing is a warning in `origin.warnings`, not a guess.

Importing the same folder twice gives the same project.

## 2. Editing operations

`POST .../patches {base_revision, patches, scope?, note?}` takes the editor's `Patch[]` and `PatchScope` as
they are. All apply or none does, and no model is involved. `POST .../patches/preview` answers the problem, or
`changed_parts` and `kept_parts`, and saves nothing.

| Patch | API | Notes |
|---|---|---|
| `insert` | `POST .../patches` | the clip needs an ID of its own |
| `update` | `POST .../patches` | of a clip (`clipId`) or a scene (`sceneId`) |
| `delete` | `POST .../patches` | |
| `replace` | `POST .../patches` | `assetId`: a file of this project |
| `split` | `POST .../patches` | the new clip is in `new_clips` |
| `trim` | `POST .../patches` | stops at the scene and at the end of the source |
| `reorder` | `POST .../patches` | |
| `transform` | `POST .../patches` | |
| `removeRange` | `POST .../patches` | what follows moves up |
| `insertFrames` | `POST .../patches` | modes gap, footage, image, freeze, scene; a new scene is in `new_scenes` |

Evidence: 1,500 random patches on the editor's demo projects, all 1,500 judged alike (889 with the same
document, 611 refused by both). 500 of them are kept as a test.

`POST .../edits` stays for setting fields of scenes, clips, tracks and compositions. A whole document is saved
with `POST .../revisions`.

## 3. Services

The interfaces of `src/lib/gateway/services.ts`. `Fits`: yes; partly (the note says what is missing); no.

| Interface | API | Fits | Notes |
|---|---|---|---|
| `projects.save` | `POST /brands/{brand}/projects/{project_id}/revisions` | yes | `{base_revision, timeline}`; the first time `POST /brands/{brand}/projects`. `409 revision_conflict` as expected |
| `projects.load` | `GET /brands/{brand}/projects/{project_id}/revisions/{number}` | yes | `number` = `current_revision` of `GET /brands/{brand}/projects/{project_id}` |
| `assets.reserve` | `POST /brands/{brand}/projects/{project_id}/uploads` | partly | needs the project; bytes follow in pieces. `duplicateOf`: `POST /brands/{brand}/library/lookup` with the SHA-256 |
| `assets.resolve` | `GET /brands/{brand}/projects/{project_id}` | yes | `assets[].url` needs the session and does not expire |
| `assets.usage` | `GET /brands/{brand}/projects/{project_id}/media` | partly | per project; the disks are not shown to Studio users |
| `render.render` | `POST /brands/{brand}/projects/{project_id}/renders` | partly | the server decides which scenes are drawn, `sceneIds` is not taken. H.264 MP4 in the project's size and frame rate only |
| `render.status` | `GET /brands/{brand}/jobs/{job_id}` | yes | `succeeded` = `done`, `needs_review` = `failed`; progress is 0 to 100. The result names the export |
| `render.cancel` | `POST /brands/{brand}/jobs/{job_id}/cancel` | yes | |
| `voice.speak` | `POST /brands/{brand}/creative` | partly | `kind: narration` with the whole script; needs `max_usd`. First `POST /brands/{brand}/projects/{project_id}/narration`: it names what is spoken already |
| `visuals.generate` | `POST /brands/{brand}/projects/{project_id}/images` | yes | needs `reason`; `size` instead of `aspect` |
| `publishing.connection` | `POST /brands/{brand}/accounts/{account_id}/check` | yes | reconnect with `POST /brands/{brand}/accounts/connect` |
| `publishing.publish` | `POST /brands/{brand}/projects/{project_id}/publications` | yes | file, cover and text come from the approval, not from the request; hashtags are part of the text |
| `calendar.push` | `GET /calendar` | no | Aureon has no Spasta Calendar to push to. This is the source for one |
| `analytics.reel` | `GET /brands/{brand}/publications/{publication_id}/insights` | partly | by the post's ID in Studio. `completion` is not offered by the platforms; unknown stays null |
| `cleanup.run` | `POST /brands/{brand}/projects/{project_id}/media/archive` | partly | archives after its own checks. Deleting has no request: it follows after the quarantine |
| `usage.totals` | `GET /brands/{brand}/creative/runs` | partly | tokens and cost per run, and `GET /brands/{brand}/creative` for the month. Render seconds and characters are not kept |
| `claude.start` | `POST /brands/{brand}/creative` | yes | see section 4 |
| `claude.command` | `POST /brands/{brand}/jobs/{job_id}/cancel` | partly | see section 4 |
| `claude.events` | `GET /brands/{brand}/jobs/{job_id}` | partly | polled, not streamed; see section 4 |
| `claude.propose` | `POST /brands/{brand}/projects/{project_id}/edit-proposals` | yes | costs one small answer; `edits` go to `.../edits` unchanged. Nothing is saved before |

## 4. Generation requests

`GenerationRequest` to `POST /brands/{brand}/creative`:

| Field | Send as |
|---|---|
| `brandId` | the path |
| `topic`, `brief`, `durationSec`, `aspect`, `language`, `instructions` | one text in `instructions` |
| `referenceAssetIds` | `asset_ids`, with `project_id` of the project that has the files |
| `voiceId` | the brand's voice, `PUT /brands/{brand}/voice` |
| `engine: claude-code+gpt` | not in one job: pictures are bought with `.../images`, before or after |
| `skills`, `deliverables` | not taken; the server states what has to be delivered |
| `checkpoint` | not there: a job delivers a project, and a person decides about it |
| (new) `reason`, `max_usd`, `idempotency_key` | required: why, the most it may cost, and the key for a repeat |

| Command | API | Notes |
|---|---|---|
| `cancel` | `POST /brands/{brand}/jobs/{job_id}/cancel` | what was used until then is paid |
| `retry` | `POST /brands/{brand}/creative` | with a new key: it may cost again |
| `continue` | `POST /brands/{brand}/creative` | `kind` parts or files with the `project_id` and the message as `instructions` |
| `approve` | `POST /brands/{brand}/projects/{project_id}/approvals` | the finished video, by a person with that right |
| `reject` | none | leave it, or ask for a change |
| `pause` | none | a job has limits of turns, time and cost instead |
| `resume` | none | |

| Event | From |
|---|---|
| `state`, `error` | the job: `status`, `progress`, `error_code`, `error` |
| `log`, `usage` | `activity` of the run in `GET /brands/{brand}/creative/runs`: turns, tools, tokens; cost when it ended |
| `plan`, `artifact`, `manifest` | not sent while it runs; the job's result names the project |

## 5. The 36 MCP tools

`python scripts/studio_mcp.py serve --editor [--allow edit]` offers the editor's names beside Studio's own.
Their inputs and outputs are the editor's contract, unchanged and checked
(`docs/studio-phase2-mcp-tools.json`). They use the same session, rights and limits as every other call.

| Tool | Offered | How, or why not |
|---|---|---|
| `studio_list_brands` | yes | the person's brands |
| `studio_list_projects` | yes | every project is a video |
| `studio_create_project` | yes | whole frame rates only |
| `studio_get_project` | yes | the newest revision |
| `studio_import_project` | no | Studio fetches nothing from a web address |
| `studio_export_project` | no | there is no package download |
| `studio_upload_asset` | no | a file belongs to a project, and bytes cannot pass through MCP |
| `studio_list_assets` | yes | the brand's library; `use_library_item` makes one a file of a project |
| `studio_create_scene` | yes | `insertFrames`, mode scene |
| `studio_update_scene` | yes | `update` |
| `studio_delete_scene` | yes | `removeRange` over the scene |
| `studio_add_clip` | yes | `insert` |
| `studio_remove_clip` | yes | `delete` |
| `studio_split_clip` | yes | `split` |
| `studio_trim_clip` | yes | `trim` |
| `studio_insert_frames` | yes | `insertFrames` |
| `studio_remove_frames` | yes | `removeRange` |
| `studio_apply_effect` | yes | `update` of the clip's effects |
| `studio_update_effect` | yes | the same |
| `studio_add_keyframe` | yes | replaces one at the same frame and property |
| `studio_replace_asset` | yes | `replace` |
| `studio_generate_voiceover` | no | it costs money and the contract has no limit; `start_creative_job` has one |
| `studio_apply_patch` | yes | with its scope |
| `studio_preview_patch` | yes | on the newest revision |
| `studio_get_render_impact` | yes | the time is an estimate: 0.65 s per frame |
| `studio_render_scene` | no | an export draws only the changed scenes anyway |
| `studio_render_project` | yes | H.264 in the project's own size and rate; a second call finds the first job |
| `studio_submit_approval` | no | approving is a person's decision |
| `studio_schedule_publish` | no | the contract does not name the project; `schedule_approved_post` |
| `studio_get_job_status` | yes | |
| `studio_get_usage` | no | render time is not kept; `get_creative_budget`, `list_creative_runs` |
| `studio_import_claude_project` | yes | `spasta://projects/<brand>/<folder>`, a folder on the server |
| `studio_get_render_plan` | yes | `contentKey` is the server's hash; a scene drawn again because of its neighbour is among the changed ones |
| `studio_get_scene_context` | yes | |
| `studio_propose_correction` | no | proposals are not kept; `studio_preview_patch` |
| `studio_report_progress` | no | Studio counts the progress of its own jobs |

26 are offered and 10 are not. Studio's own tools for the same: `create_project`, `apply_patches`, `preview_patches`.

## 6. Pictures and sound

Studio had a compositor of its own (B10), written without the editor's source. Measured against the
editor, as the mean difference of a pixel (0 to 255):

| | B10 as it was | B10 now | The editor's code on the server |
|---|---|---|---|
| rectangle, circle | 12.6, 14.8 | at most 0.4 | 0 |
| blend modes | 25 to 52 | 0 | 0 |
| order of layers | 52 | 0 | 0 |
| picture without `fit` | 64 | 0.8 | 0.2 |
| wide video | 204 | 0.9 | 0.1 |
| loop | 37 | 0.1 | 0.1 |
| transitions | 12 to 127 | at most 0.2 | 0 |
| text | differs | refused | 0 |
| 3D, particles, effects, masks, cameras, word captions | refused | refused | 0 |
| sound, difference to the editor's mix | not measured | about -65 dB, loop -21 dB, equaliser refused | -86 dB or less |

The last column is the choice of B19: `studio-engine/` holds the editor's compositor, sound mix, effects and
fonts **unmodified** (24 files; `SOURCES.sha256`), and `app/studio/engine.py` runs them in a headless Chromium. FFmpeg gives it
the video frames by number. 44 single cases and 49 frames of 8 whole projects were compared: 0 everywhere
except where a video is decoded (at most 0.1). The first drawing of a glyph or picture differs slightly from later
ones in the editor too (at most 0.67).

- The page has no network. Every request is answered by Studio from the built page and the project's files.
- **Pictures** go to and from the page through one file of the browser's private file area, found by a random mark
  (`Running._share`). As base64 in the debugging pipe they took most of the time. Where the file is not found
  the pipe is used, with the same pictures but several times slower, and the worker logs `studio_engine_slow`. All canvases are kept in ordinary memory (`cpu-canvas.ts`).
- **Drawing:** at 1080 x 1920 on 2 cores, on a machine that was also rendering, 40 frames: with video and
  Telugu text 61 ms a frame (before: 683), as a finished MP4 173 ms (before: 879); text only 74 ms (163) and
  107 ms (189). A 30-second reel of that kind takes about 2.6 minutes at this rate, and later only its
  changed scenes. 3D takes longer.
- **Memory** with two full-size videos and text, without the encoder: 1.0 GB at 1080 x 1920, the same with and
  without the shared file. At 2160 x 3840 it was 2.6 GB, more than the worker has, nearly all of it for
  decoding the videos: give the worker more memory before such projects are drawn there.
- **Same version on both sides:** `engine.EDITOR` names the editor's drawing code by a hash. The editor writes the
  same one into its `docs/contracts/compositor.json` and its CI fails when its code no longer fits. The render plan
  gives as `compositor` what drew the finished export, or what the worker says it would draw with, so that the editor can say when the two differ. New files are brought here with
  `node scripts/compositor-contract.mjs --copy <this repo>/studio-engine` in the editor's repo; then set `EDITOR`.
- **Keys of 31 December 2026:** a scene's key no longer has the project's id, unused colour tables or
  volume keys in it. Scenes that were drawn or delivered before, and not exported yet, are therefore
  made again, and once more after a rollback; finished exports are found as before. Look for such
  projects before the release.
- **Switching it on:** `deploy/compose.studio-engine.yaml` (a larger image) or
  `deploy/compose.studio-engine-disk.yaml` (browser and page in a folder on the media disk, made by
  `scripts/ops/studio_engine_disk.sh`; one page per version of the drawing code, so releases can overlap), `STUDIO_COMPOSITOR_ENABLED=true`,
  `STUDIO_ENGINE_DIR=/opt/studio-engine`, `STUDIO_ENGINE_SANDBOX=false`. The worker writes down what its engine can
  draw (`engine.json` in the Studio folder), so the render plan is right. Until then it says `engine_offline`.
- **Chromium's inner sandbox** cannot start in the worker's container, which has no capabilities. The
  container is then the boundary. The page runs only the editor's code; projects bring data, not scripts.
- **The browser counts too.** These numbers are from the same kind of browser on both sides, a headless shell.
  A person edits in the full Chrome, which smooths the edges of text a little differently: with the same build
  0.04 to 1.35 on average in five small frames with much text (108 x 192). Layout, colours and timing are the same.
- **Not exact:** shapes with text use a font of the machine, in the editor too. 3D is drawn without a video card
  here; a person's own computer may smooth its edges a little differently.

Without the engine Studio draws the smaller set of docs/54 and refuses the rest by name. It never mixes both
in one export.

## 7. What is drawn again

The server decides. A scene's key covers its picture only: its layers with compositions unfolded, the bytes
of the files it shows, and its neighbours where a transition needs them. Names, notes, locks, scripts and what
the browser claims about hashes are not in it.

- Unchanged scenes and files are used again, also after an undo and across revisions.
- The sound is one part of its own: a new title does not mix it again.
- 500 random edits: Studio never kept a scene that the editor draws again. In 38 cases the editor draws a scene
  again only because a sound or a file list changed, and Studio does not. 40 frames of kept scenes were
  drawn both ways: all identical.

## 8. Found in the frontend

Nothing was changed there. In order of weight:

1. For a layer over several scenes, `visualOf` (`patch.ts`) counts every scene it began before as if it began with that
   scene. When such an animated layer is moved, those scenes can keep an old picture. The server does not have this
   mistake.
2. `docs/contracts/effects-registry.json` and `project.schema.json` are older than the code: 18 effects differ and
   `origin.ownHashes` is missing. Studio uses files generated from the code.
3. The demo projects do not pass the editor's own `checkProject`: tracks for `model3d` and `shape` are missing, and
   voice clips are longer than their sounds. Saved as they are, the server refuses them for the same reasons.
4. `fontSpecs` does not see text inside compositions: its first frame can use another font.
5. Unknown fields are dropped without a word, and `a//x.mp4` is accepted as a path.
6. A loop is one sample shorter at each pass than its source.
