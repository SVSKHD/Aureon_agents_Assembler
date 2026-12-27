# 56. Spasta Studio backend: readiness report

2026-12-27, for the stack #111 to #118. It answers every finding of the review of #111. Rules and
operation: docs/54. Frontend: docs/55. Contract: `docs/openapi-studio.json`.

## Verdict

- **Code: ready for review**, pull request by pull request, in order. All are drafts; none is merged.
- **Production: not yet.** No live platform call and no real Claude job was ever made; the
  `studio-creative` image was never built. Section 5 lists what is needed first.
- The frontend can start on the contract now, except for the native timeline editor (section 4).

## 1. The stack

| PR | Content | Migration |
|---|---|---|
| #111 | Merge blockers M1-M3; clock-independent market test | |
| #112 | Brands, permissions, projects, revisions, approvals, jobs | 0059 |
| #113 | Accounts and publishing: Instagram, Threads, YouTube | 0060 |
| #114 | Editing, partial rendering, uploads, proxies | |
| #115 | Creative jobs with Claude, budgets | 0061 |
| #116 | Calendar, insights, weekly reports | 0062 |
| #117 | Retention; removal of the B8 reference | 0063 |
| #118 | Contract, handoff, this report | |

Merge in this order. Merging to `main` deploys by itself, so each merge needs its own decision.
0056-0058 belong to the open PRs #104-#106: if those merge first, set `down_revision` of 0059 to the
new head. 0061 rewrites the list of budgets in `ai.usage`; compare it with theirs then.

## 2. Findings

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
| D8 | Removed #117 | The Studio MCP server is gone. A creative job gets only the clips it needs: `a_part_gets_only_its_own_clips` |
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

## 3. What was tested

- Against fakes: every publishing path, two real PostgreSQL sessions for races, killed workers.
- With real FFmpeg, in CI only: exports, joins, proxies, sound in step.
- Migrations 0059-0063: up, down to 0055 and up again on an empty database; each refuses to go
  down while it holds data that would be lost.
- **Never run:** a live Instagram, Threads or YouTube call, a real Claude job, the creative
  container, a restore of Studio media, load with real 4K files.

## 4. Not possible with what exists

| Request | Why | What it needs |
|---|---|---|
| Rendering an edited native timeline exactly as the editor shows it | Studio's own compositor draws a stated subset (docs/54); the editor's source is not in this repository | The editor's team confirms the assumptions; for the rest the editor delivers the parts |
| GPT Image | Built (docs/54, Pictures), off; never run against OpenAI | The owner's key, price and budget |
| AI Awaaz from the server | It is connected to a person's Claude account | A server API key and a budget |
| Synchronising with a "Spasta Calendar" | Aureon has no calendar service | Nothing, if the Studio calendar is enough |
| Reach over a week as unique people; units of Reels watch time | Meta's pages do not say | Shown as "not stated" |

## 5. Before production

1. Review and merge in order; re-run `deploy/sql/roles.sql` after the migrations.
2. Platform apps, their secrets, and app review where Meta or Google asks for it.
3. **One test account per platform, and permission to post to it.** Test one post of every type.
4. Check that Meta can download media through Cloudflare: the public route allows 60 requests a
   minute per address, which could be too few for a large carousel.
5. For creative jobs: a separate Claude login, budgets, and a first small job. A job can reach the
   internet and read that login.
6. **A copy of the media.** The nightly backup holds Studio's tables only; videos exist once.
7. Leave retention off until a restore was tried.

## 6. Resources

| | Limit |
|---|---|
| `studio-worker` | at most 2 CPUs with a low weight, 2 GB; one encoder at `nice 19` |
| `studio-creative` | off by default, one job at a time |
| Scheduler | tasks in the existing scheduler, no new service |
| Disk | everything under `STUDIO_DIR` on the HDD; cache up to `STUDIO_CACHE_MAX_GB`, nothing new below `STUDIO_MIN_FREE_GB` |

No hardware is needed. PostgreSQL stays on the HDD, by an earlier decision of the owner; "databases
on the SSD" in the request for this work contradicts that and was not carried out.
