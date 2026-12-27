# 56. Spasta Studio backend: readiness report

2026-12-27, for the stack #111 to #130 and B19 on top of it. Rules and operation: docs/54. Frontend:
docs/55. The Phase 2 editor: docs/58. Contract: `docs/openapi-studio.json`.

PASS: a test shows it. PASS (simulated): the test ran against a stand-in for the outside service.
NOT RUN: possible, not done. BLOCKED: needs something from outside this repository.

## Verdict

- **Code: ready for review**, pull request by pull request, in order. All are drafts; none is merged.
- **Production: not ready.** No post was ever sent and no paid job, picture or voice was ever made. The
  engine that draws like the editor was measured on this server's CPU, not used in production. A green CI does not change that. Section 6 lists
  the tests that are missing, section 8 what has to be there first.
- Everything that costs money, posts or deletes is off by default.
- The frontend can start on the contract now (section 5).

## 1. The stack

| PR | Content | Commit | Migration |
|---|---|---|---|
| #111 | Merge blockers M1-M3; clock-independent market test | 4db5c33d | |
| #112 | Brands, permissions, projects, revisions, approvals, jobs | 67304aad | 0059 |
| #113 | Accounts and publishing: Instagram, Threads, YouTube | 80509829 | 0060 |
| #114 | Editing, partial rendering, uploads, proxies | 4e9ad044 | |
| #115 | Creative jobs with Claude, budgets | cd2d8880 | 0061 |
| #116 | Calendar, insights, weekly reports | 21e60ab5 | 0062 |
| #117 | Retention; removal of the B8 reference | 0f20f369 | 0063 |
| #118 | Contract, handoff, first readiness report | 2dc952aa | |
| #119 | B9a: editable delivery | 18973679 | |
| #120 | B9b: progress, runner state, named limits | fb3e8f69 | 0064 |
| #121 | B9c: pictures by OpenAI, narration in segments | 2042ef1b | 0065 |
| #122 | B10: compositor for native timelines | ea7caa5d | |
| #123 | B11: edits for one scene from a wish | 7627fe99 | |
| #124 | B12: library of media and templates | cd89c832 | 0066 |
| #125 | B13: checks of a finished video | fb850708 | |
| #126 | B14: login checks, publishing setup | b1864855 | |
| #127 | B15: content performance | 3fd84859 | |
| #128 | B16: content plan and posting queue | 9538d64f | 0067 |
| #129 | B17: media backup with restore tests | c1eee14d | 0068 |
| #130 | B18: MCP bridge, whole-way test, this report | bb20abce | |
| B19 | Phase 2 editor: schema 5, its compositor, patches, Claude package, MCP names | this one | |

## 2. The stages B9a to B18

Code is in `app/studio/` unless a path is given; tests are in `tests/`, without `test_`.

| Stage | Code | Works | Open |
|---|---|---|---|
| B9a | `creative_delivery.py` | PASS: flattened, hidden or misfitting deliveries are refused and kept (`studio_creative_delivery`, `studio_creative_db`) | Delivery by a real job: NOT RUN. Opening it in the real editor: NOT RUN |
| B9b | `creative.py`, `spool.py`, `app/workers/studio_creative.py` | PASS: image built; the real Claude Code 2.1.355 keeps limits, cancelling and tools against a local stand-in for its server (`scripts/studio_creative_selftest.py`). PASS (simulated): budget, progress, recovery | A paid job: NOT RUN, needs login and budget |
| B9c | `images.py`, `narration.py` | PASS (simulated): bought once, reserved, never repeated; only changed segments are missing (`studio_generate_db`) | Real OpenAI picture: NOT RUN. AI Awaaz from the server: BLOCKED, no public API or server login. Uploading its audio works |
| B10 | `drawable.py`, `compositor.py`, `rendering.py` | PASS with real FFmpeg: media, text, shapes, keyframes, the listed effects and transitions, sound (`studio_compositor`). The rest is refused by name | Answered by B19: measured against the editor. Georgia: BLOCKED, no font file |
| B11 | `proposals.py`, `edits.py` | PASS: edits by hand use no AI; one changed scene is made again. PASS (simulated): proposals stay in their scene (`studio_proposals_db`) | Quality of real answers: NOT RUN |
| B12 | `library.py` | PASS: one copy per file, rights, expiry, sharing, templates (`studio_library_db`) | Blender on the server: NOT RUN, it is not in the containers; results are uploaded or imported |
| B13 | `qa.py` | PASS with real FFmpeg on made files (`studio_qa`); a failed check stops an approval (`studio_qa_db`) | Thresholds on the brands' real videos: NOT RUN |
| B14 | `platforms/`, `accounts.py`, `publications.py` | PASS (simulated): login, checks, schedule, lost answers, one post (`studio_publishing_db`) | Real login and post: BLOCKED, needs apps, test accounts and permission |
| B15 | `insights.py`, `weekly.py`, `performance.py` | PASS (simulated numbers): unknown is not 0, equal ages, own peers (`studio_performance_db`, `studio_insights_db`) | Real numbers: BLOCKED. Audience retention curves are not read |
| B16 | `planner.py`, `calendar.py` | PASS: rules make drafts only, inside budgets; queue (`studio_planner_db`) | "Spasta Calendar": BLOCKED, Aureon has no such service; `GET /calendar` is the source for one. A rule with a paid job: NOT RUN |
| B17 | `copies.py`, `backup.py`, `retention.py` | PASS on temporary folders: verified copies, restore, no deleting without a tested copy (`studio_backup_db`, `studio_retention_db`) | A real second disk: BLOCKED, the owner chooses it. Rebuild after a lost disk: NOT RUN |
| B18 | `scripts/studio_mcp.py` | PASS: protocol, levels, limits (`studio_mcp`); Claude Code 2.1.355 connects to it. PASS (simulated): brief to archive (`studio_end_to_end_db`) | A conversation with Claude that uses the tools: NOT RUN |

### B19, the eleven requirements

| # | Requirement | State | Shown by |
|---|---|---|---|
| 1 | Schema 5 beside 3 and 4 | PASS | `studio_phase2`: `schema_5_documents_are_judged_alike`, `the_editors_own_projects_are_accepted`; the older schemas keep their tests |
| 2 | Delivery contract for Phase 2 | PASS (simulated) | `studio_creative_delivery`, `studio_creative_db`: `editable-v2`, and v1 still. A real job: NOT RUN, needs login and budget |
| 3 | Compositions, scene notes, sources, covers, hashtags | PASS | `compositions_unfold_as_in_the_editor`; `a_claude_package_is_imported_once` |
| 4 | The Claude project manifest | PASS | `a_claude_package_becomes_the_editors_project`: equal to what the real importer made |
| 5 | Comparison of the compositors | PASS | docs/58, section 6; `frames_are_the_editors` |
| 6 | The supplied compositor reused | PASS | 24 files unmodified: `the_editors_source_is_unmodified` |
| 7 | Operations, generation, services mapped | PASS | docs/58, sections 2 to 4; `studio_map`; `every_patch_gives_the_editors_document` |
| 8 | The 36 MCP tools | PASS: 26 offered, 10 refused with a reason | `the_editors_tools_do_what_their_contract_says` |
| 9 | Selective rendering, reuse, the server decides | PASS | `only_changed_scenes_are_made_again`; the whole-way test draws one of two scenes again |
| 10 | Tests with real Phase 2 projects | PASS | `tests/fixtures/studio_phase2/` |
| 11 | OpenAPI and the frontend guide | PASS | `studio_contract`; docs/55, docs/58 |

The whole-way test uses the real API, PostgreSQL, worker, runner and bridge. The `claude` program, FFmpeg,
the drawing and the platforms are stand-ins in it; the first three have tests of their own with the real
program (B9b, B10, B13), the platforms have none.

## 3. Findings of the review of #111

Tests are in `tests/test_studio_*.py`, named without `test_`.

| ID | State | How, and the test that shows it |
|---|---|---|
| M1 | Fixed #111 | `config.py` is as on main; settings are in `app/studio/settings.py`. Both closure checks pass; the lock was not changed |
| M2 | Fixed #111 | Every Studio admin route is pinned in `tests/test_route_auth.py` |
| M3 | Fixed #111 | CI installs FFmpeg and fails without it: `media_tools_are_installed` |
| Sunday test | Fixed #111 | The market-data test has a fixed clock |
| C1 | Fixed #112, #113 | The approval holds every destination's text, media and options: `an_override_is_part_of_what_is_approved`, `an_altered_approval_is_refused_before_the_publish_call` |
| C2 | Fixed #113 | Partial unique index, row locks, lease check: `two_simultaneous_requests_make_one_post`, `a_worker_without_the_lease_cannot_start_the_publish_call` |
| H1 | Fixed #113 | The professional id is stored: `instagram_ids_are_not_the_same_number` |
| H2 | Fixed #113 | `temporary_problems_only_delay_a_post`, `every_documented_container_status` |
| H3 | Fixed #113 | `a_person_can_confirm_a_post_by_its_id`, `an_unknown_outcome_waits_for_a_person` |
| H4 | Fixed #112, #113 | Leases, one slot per brand: `a_worker_killed_while_publishing_leaves_one_post_and_blocks_nobody`, `a_crashed_worker_loses_its_job_and_cannot_finish_it` |
| H5 | Fixed #113 | `a_late_post_is_missed_and_not_sent` |
| H6 | Fixed #113 | `connecting_belongs_to_one_person_session_and_brand` |
| H7 | Fixed #112 | Grants and audit rows: `a_brand_exists_only_for_people_with_a_grant`, `brands_are_isolated` |
| H8 | Fixed #115 | Aureon's gateway for texts, reserved budgets for jobs: `money_is_reserved_before_anything_starts` |
| H9 | Fixed #115 | `every_limit_reaches_claude_and_no_secret_does`, `a_run_ends_at_its_limits` |
| H10 | Fixed #112, #114 | One encoder at low priority, limits, free-space guard: `one_encoder_serves_the_brands_in_turn`, `low_space_refuses_writes` |
| H11 | Fixed #112 | `serving_never_hashes_and_notices_a_changed_file` |
| H12 | Fixed #112 | Files are hashed outside transactions |
| D1 | Fixed #114 | `a_lost_export_is_rendered_again_under_a_new_id`; a failing job never stops its lane |
| D2 | Fixed #116 | `failing_posts_make_room_for_the_others` |
| D3 | Fixed #117 | Cancelled posts do not count: `only_finished_projects_are_archived` |
| D4 | Fixed #117 | `archive_and_restore_after_publishing`, `interrupted_moves_are_finished_in_the_night`, `nightly_archive_then_delete_after_the_quarantine` |
| D5 | Fixed #112 | `hostile_json_is_refused_with_a_reason` |
| D6 | Fixed #112 | `a_10000_clip_parent_chain_validates_quickly` |
| D7 | Fixed #112 | Summaries and paging: `project_list_pages_without_gaps` |
| D8 | Removed #117, new in #130 | The old MCP server is gone; the new bridge has no rights of its own: `the_bridge_can_do_no_more_than_its_person`. A creative job gets only the clips it needs: `a_part_gets_only_its_own_clips` |
| D9 | Removed #112 | The preview app is gone, and nothing opens the disk without its marker: `nothing_is_touched_without_the_mounted_disk` |
| D10 | Fixed #113 | Checked at approval, with the reason: `a_format_problem_is_named_before_posting` |
| D11 | Fixed #113 | `a_full_quota_waits` |
| D12 | Fixed #113 | The settings cipher with rotation, and alerts: `key_rotation_covers_publishing_logins`, `tokens_are_renewed_and_a_refusal_is_visible` |
| D13 | Removed #117 | No event stream; clients poll a job (docs/55) |
| D14 | Fixed #112 | `import_limit_is_checked_before_hashing`, `symlinks_hard_links_and_special_files_are_refused` |
| D15 | Fixed #114, #117 | `old_work_is_removed_and_new_work_is_not`, `leftovers_of_crashes_are_removed` |
| D16 | Fixed #113 | A lost answer is looked up for 30 minutes, then a person decides |
| D17 | Fixed #112 | Workers log the error class with the job; causes are stored as codes |
| D18 | Fixed #113 | The global log level is untouched; secrets are redacted: `secrets_in_urls_are_redacted_from_logs` |
| D19 | Fixed #117 | No Studio code is exempt from ruff or mypy |
| D20 | Fixed #112 | The heartbeat runs beside the work until the result is stored |
| Low 1 | Fixed #115 | A job is refused while the runner is off, not stored as blocked |
| Low 2 | By design | A known folder with other content is a 409. New files come in as uploads and revisions |
| Low 3 | Removed #117 | Unused contract files |
| Low 4 | Fixed #112 | docs/54, CHANGELOG |

The B8 code was removed because everything it did well was ported. It stays in the history of #111.

## 4. Not possible with what exists

| Request | Why | What it needs |
|---|---|---|
| AI Awaaz from the server | It is connected to a person's Claude account | A server login and a budget |
| Synchronising with a "Spasta Calendar" | Aureon has no calendar service | Nothing, if the Studio calendar is enough |
| Preparing a post and stopping before it is public, as a rehearsal | Not built; the login check sends nothing | A test account is the safer rehearsal |
| MCP while the API sits behind Cloudflare Access | The bridge has no Access login | A decision of the owner about an Access login for it |
| Reach over a week as unique people; units of Reels watch time | Meta's pages do not say | Shown as "not stated" |

## 5. What the frontend has to do

docs/55 has every screen with its calls. Before it can go live:

1. Generate types from `docs/openapi-studio.json`, and send the session cookie and `X-CSRF-Token`.
2. Look at the findings in docs/58, section 8. The first one can show an old picture.
3. Say when the timeline schema, the effects or the compositor change: Studio holds copies of them
   (`app/studio/*.json`, `studio-engine/frontend/`).
4. Show unknown numbers as unknown, `needs_review` without "try again", and `drawable: false` with its reason.
5. Name the page for `STUDIO_CONNECT_PAGE`.

## 6. Live tests that are missing

In this order; each needs the owner's permission.

| Test | Needs | Cost |
|---|---|---|
| Import, edit, export and check one real video per brand | A deployed `studio-worker` | none |
| Restore drill from another disk | A backup target | none |
| Login and `check` per platform | Platform apps, one test account each | none |
| One post of every type to a test account, then its numbers after a day | The above; posts are public | none |
| One small creative project | Claude login for the container, budget | up to the `max_usd` chosen |
| One picture | OpenAI key, price list, budget | the price of one |
| One text and one edit proposal | `STUDIO_TEXT_BUDGET_USD` | cents |
| MCP with Claude Code, reading only | A login | none beyond the person's Claude plan |

Also not measured: large 4K files, and a history of thousands of posts.

## 7. Resources

| | Limit or measurement |
|---|---|
| `studio-worker` | at most 2 CPUs with a low weight, 2 GB; one encoder at `nice 19` |
| `studio-creative` | off by default, one job at a time |
| Drawing 1080x1920 on 2 cores | still picture 54 frames a second, video with title 6, slow zoom 3.3, turning zoom 2.3; at most 521 MB. With the editor's engine 0.2 to 0.7 s a frame, 3D more, at most 1.1 GB: about 9 minutes for a 30 s reel, later only its changed scenes |
| Checks | 1.4 s for a 17 s video |
| Backup | one copy at a time, 20 MB/s, 20 GB per brand and night; as much space as the media without proxies |
| Scheduler | tasks in the existing scheduler, no new service |
| Disk | everything under `STUDIO_DIR` on the HDD; cache up to `STUDIO_CACHE_MAX_GB`, nothing new below `STUDIO_MIN_FREE_GB` |

No GPU, SSD or other hardware is needed to run it. A backup needs a second disk or network share that the
owner already has: with one disk there is no independent copy. PostgreSQL stays where it is.

## 8. Before production

1. Review and merge in order. **Merging to `main` deploys by itself**, so each merge needs its own decision.
2. 0056-0058 belong to the open PRs #104-#106: if those merge first, set `down_revision` of 0059 to the
   new head, and compare the list of budgets in 0061 with theirs.
3. Back up the database, migrate 0059 to 0068, re-run `deploy/sql/roles.sql`, grant people their brands.
4. Start `studio-worker`. Everything else stays off until its live test:

| Switch on | Setting | First |
|---|---|---|
| Drawing | `STUDIO_COMPOSITOR_ENABLED` | The image `studio-engine` (`deploy/compose.studio-engine.yaml`), then one real export looked at by a person |
| Publishing | `STUDIO_PUBLIC_BASE_URL`, app ids and secrets, `STUDIO_PUBLISHING_ENABLED` | `GET /publishing/setup` names nothing missing; Meta can download media through Cloudflare (60 requests a minute per address) |
| Insights | `STUDIO_INSIGHTS_ENABLED` | Connected accounts |
| Creative jobs | `STUDIO_CREATIVE_ENABLED` and two budgets | A separate Claude login: a job can reach the internet and read it |
| Texts, pictures | `STUDIO_TEXT_BUDGET_USD`; `STUDIO_IMAGE_BUDGET_USD`, `STUDIO_IMAGE_MAX_USD_EACH` | Key and prices |
| Content rules | `STUDIO_AUTOMATION_ENABLED` | Creative jobs have worked for a while |
| Media backup | `STUDIO_BACKUP_DIR` | Another disk. **Until then every video exists once**: the nightly backup holds tables only |
| Deleting | `STUDIO_RETENTION_ENABLED` | A restore was tested |

5. Going back: switch the setting off. Each migration refuses to go down while it holds data that would
   be lost.

Aquakart is refused by a database constraint, and none of this touches its automation in Aqua CRM.
