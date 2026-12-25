# Phase 5 handover (from Phase 4, Dynamic AI Agent Builder)

Phase 5 (Agent Observatory) has **not** started. This handover lists what Phase 5 can build on,
what is still blocked, and the open items Phase 4 carries forward.

## 0. Phase 4 status: COMPLETED, deployed in dark-launch mode (closed 2026-12-25)

Final production state, all features off. Phase 5 has **not** started and needs the owner's
separate approval. The closure record is PHASE_4_PRODUCTION_DEPLOYMENT_REPORT.md §13.

## 0.1 Priority technical debt (owner-assigned, 2026-12-25)

| Priority | Item | Facts | Next step |
|---|---|---|---|
| **P0** | Root disk capacity and safe storage remediation | `/` (196 G) at 97%, ~7 G free; `/var/lib/docker` lives on it. Docker reports: build cache 48.6 GB (0 active, 19.5 GB reclaimable by its own count), images 64.3 GB (32.9 GB not used by a container, which **includes the rollback tags**), 63 dangling images, 139 volumes (10.1 GB not attached). `/home/svskhd8` 33 G (`work` 16 G, `.cache` 8 G). The HDD `/mnt/spasta-data` (1.8 T) has 1.7 T free. A deploy that rebuilds app layers needs ~2 GB. | Plan in PHASE_4_PRODUCTION_DEPLOYMENT_REPORT.md §13.3. Every step needs the owner; nothing has been pruned. |
| **P1** | `roles.sql` permission widening (B-11) | Widens 4 narrowed `orch`/`plugins` grants on production data | Fix `roles.sql` to re-narrow after the generic DML grant; test on a restored copy (grant diff must be empty). **Do not run `apply-db-roles.sh` until then.** |
| **P1** | Database-aware deployment rollback (B-13) | `deploy.sh` re-tags images only; after `migrate` the old code faces a newer head | Record the pre-deploy head; on rollback, downgrade with the new image before starting the old one (keep-data downgrades), or refuse auto-rollback across a migration and page the owner |
| **P1** | Daily AI budget concurrency protection (B-3b) | `block()` checks, then acts; concurrent requests can each pass | Serialize the check (row lock or advisory lock) with a concurrency test, before any real AI |
| **P1** | Next scheduled backup includes all schemas and restores | First run with all 18 schemas: 2026-12-25 20:49Z | Check its `MANIFEST.json` lists `orch.*`, `plugins.*`, `learning.*`, `builder.*`; restore it with `scripts/ops/restore.sh --target-db` on an isolated Postgres 17 plus the database ACL; compare row counts |

## 1. State at handover (final, 2026-12-25, after the dark launch)

| | |
|---|---|
| Backend | PR #94 merged, `main` `7dd8725`, deployed 08:51Z 2026-12-25 (PHASE_4_PRODUCTION_DEPLOYMENT_REPORT.md) |
| Frontend | PR #141 merged, `dev02` `4d231f7`, live 08:55Z (`releases/4d231f7dbd9d`) |
| Docs | PR #97 (this report and handover), merged with a documentation-only redeploy |
| Migration head | **0052** (`builder`; renumbered from 0051 after Learning Studio took 0051) |
| roles.sql | **Not** re-applied: 0052 grants `builder` itself, and re-applying `roles.sql` would widen four Phase 2/3 grants (handover B-11) |
| Flags | `BUILDER_ENABLED=false`, `BUILDER_AI_ENABLED=false`, budget $0, `SANDBOX_ENABLED=false` (verified in the running API) |
| Real AI calls in Phase 4 | 0 (`ai.usage` 325 rows / 5,923,459 tokens before and after) |
| Generated code executed | Never |
| Plugins activated | None: 53 active, 9 draft, integrity hash unchanged |
| Nightly backups | now include every app schema (`lib.sh` `OWNED_SCHEMAS`), from tonight's 20:49Z run |

New open items from the deployment:

* **B-11 roles.sql widens grants.** On production data, `deploy/sql/roles.sql` (main and Phase 4
  alike) gives `aureon_app` DELETE+UPDATE on `orch.control_requests`, DELETE on
  `orch.side_effects` and UPDATE on `plugins.artifacts` / `plugins.lifecycle_requests`, which
  the migrations had narrowed. Do not run `apply-db-roles.sh` until roles.sql re-applies those
  narrow grants after its generic DML grant.
* **B-12 database ACLs are not in pg_dump.** Restores need production's database ACL
  (recorded in each pre-deploy backup's `database-acl.txt`) or a `roles.sql` run.
* **B-13 auto-rollback after a migration.** `deploy.sh` rolls back images only. A failure after
  `migrate` leaves the database at the new head; downgrade with the new image first.
* **B-14 Escape after menu-opened Agent Builder (live).** One `[role=dialog]` was still present
  500 ms after one Escape on the live site; not investigated. Add to the Escape-key item.

## 2. What Phase 5 can build on

* **Responsibility matrix** (IMPLEMENTATION_REPORT §6). For each operation it states:
  * Python vs AI, and why AI is needed;
  * where AI can be switched off, where the user intervenes, where approval is needed;
  * what becomes reusable, and which repeats cost 0 tokens.
* **`builder.ai_calls`**. One row per attempt, including blocked and invalid output. Fields:
  * provider, requested and actual model;
  * purpose, reason, requirement and proposal ids;
  * tokens, cost (`NULL` = unknown), duration, attempt, result and error code.
  * It joins `ai.usage` by `usage_id`.

  This is the event source an Observatory needs for "why did this agent call a model".
* **`GET /api/v1/builder/usage`** keeps creation costs (builder AI) apart from execution costs
  (runs of builder workflows). Unknown values are `null`, never 0.
* **Requirement → resolution → proposal → approval → published workflow → runs** is fully
  linked through ids: requirement and proposal ids, `ApprovalRequest.target=proposal:<id>`,
  `published_workflow_id`, the `orch` runs.
* **Phase 3 traces** (`orch.*`, durable) remain the execution record.

## 3. Blockers carried forward (need the owner)

| # | Item | Why it matters | Next step |
|---|---|---|---|
| B-1 | **gVisor (`runsc`) not installed** | No sandbox, so generated plugins can never be tested by execution or activated; untrusted execution stays disabled | The owner runs `scripts/ops/gvisor-owner.sh` (`PHASE_3_GVISOR_RUNBOOK.md` §0), then a separate approval to enable the sandbox |
| B-2 | **Sandbox validation** never run in production | Isolation, egress refusal, limits and no-downgrade are unproven on this host | After B-1 |
| B-3 | **Anthropic credential rejected** (`ai_models_unavailable` / `ai_auth_failed`) | Real builder AI is impossible; tests use a controlled fake. Gemini and OpenAI keys exist but were not verified, and the builder does not use them (no silent provider switch). | The owner configures a working credential; then `AI_MODEL_PRICES` (empty today, so cost would be `unknown`) and a builder budget |
| B-4 | **coding-worker → Redis** (`private-ai` network only) | `app_settings_report_failed` every 5 minutes | Network attach (owner) |
| B-5 | **TD-07 server CI gate** | Needs sudo | Owner |
| B-6 | **Retention windows** | `RETENTION_CLEANUP_ENABLED` stays off until `PLUGINS_EXECUTION_RETENTION_DAYS` / `ORCH_TASK_RETENTION_DAYS` are confirmed. The builder tables have no retention yet. | Owner decision; then add builder retention |
| B-7 | ~~Backups leave out new schemas~~ **Fixed and deployed** | `OWNED_SCHEMAS` now lists every app schema (`aureon devops orch music plugins fitness places learning builder` added, `6ca696c`). First scheduled run with them: 2026-12-25 20:49Z. Database-level ACLs are still not in the dump (B-12). | Check tonight's `MANIFEST.json` row counts include `orch.*`, `plugins.*`, `builder.*` |
| B-8 | **Production approval-flow validation** | The `builder.workflow` approvals are tested locally only (another person, password re-entered). Production needs a **second approver account**: the requester cannot approve. Before generated-plugin activation, decide a stricter `plugin.version` policy (today the `*` fallback allows self-approval). | First enabled step of the dark launch (runbook) |
| B-9 | ~~Cross-user artifact retrieval~~ **Verified in production** (runtime artifacts) | 2026-12-25: user B got 404 on user A's run artifact and its version; A got 200. Builder-object cross-user checks still need the builder enabled. | Builder part: with stage 5 of the runbook |
| B-3b | **Daily AI budget concurrency race** | `block()` checks the daily count, then acts: concurrent requests can each pass (overshoot up to concurrency x `BUILDER_AI_MAX_ATTEMPTS`). Bounded today by the monthly builder budget ($0) and AI off (PHASE_4_SECURITY_REPORT residual risks) | Serialize the check (row or advisory lock) before real AI is enabled |
| B-3c | **Phase 3 UTF-7 validation gap** | `app/plugins/validation.scan_source` (Phase 3 `import_bundle`) still parses the `str`, so the F2 UTF-7 coding-cookie trick passes the Phase 3 scan for non-builder bundles. Left unchanged because the module is in the built-in closure | A reviewed closure change, or a bytes-level cookie check before `scan_source` |
| B-10 | **Keyboard and screen-reader pass** (runtime F-3, now also the builder) | Keyboard checked locally (tabs: arrows, Home, End; Tab into the panel; Ctrl+Enter submits; Escape closes when opened from the menu). No screen-reader pass done. | Phase 6 (as decided for F-3), or earlier if the owner wants it |

Places PR #89 is no longer a blocker: the owner merged it before Phase 4 (`c9c6beb`, migration
0050), and `closure --check` passes on the feature branch.

## 4. Open engineering items from Phase 4

| # | Item | Notes |
|---|---|---|
| H-1 | Daily AI-limit race (check-then-act in `BuilderAi.block`) | Concurrent requests can overshoot by up to concurrency × max attempts. Fix: an advisory lock or a counter row per user per day. Must be closed before real AI. |
| H-2 | Proposal revision race (`max+1`) | Concurrent revisions: one gets an IntegrityError → 500. Fix: retry, or lock the requirement row. |
| H-3 | Phase 3 `validation.scan_source` parses the `str` (UTF-7 cookie gap for non-builder bundles) | The builder refuses such cookies. Fixing Phase 3 changes built-in closures: a reviewed plugin-version and lock update. |
| H-4 | Design-prompt parameters are not clipped | Clip like the text (4000 characters), or summarise to names and types. |
| H-5 | `/status` shows platform-wide builder spend | Aggregate only; decide whether users should see it. |
| H-6 | Hash chain and digests are unkeyed | A DB-level writer could re-forge them consistently; consider an HMAC with a server key. |
| H-7 | Vocabulary coverage | Deterministic resolution covers 4 known patterns plus the plugin catalogue. Everything else is AI or a refusal. Growing the vocabulary is the cheapest way to cut AI use. |
| H-8 | Builder workflows and approvals in graph runs | Inherited: the compiler rejects `approval_required` plugins (Phase 3 debt 2). |
| H-9 | `budget_used` / wall-time gaps, cache tokens not in `ai_tokens` | Inherited from Phase 3 (debt 6 and 8). |

## 5. Frontend (Astra) items

* The approvals link goes to the inbox, not to the specific request.
* No editor for spec overrides, whole definitions, or adding and removing steps. The API supports
  definition and patch edits; the UI edits parameters and step config.
* The shared `SwitchToggle` lacks `type="button"`, so it can submit an enclosing form.
* Submit has no `created` flag: a replayed submit looks the same as a new one.
* GET retries on 503 delay the `builder_disabled` state by about 1.2 s.
* **Deep links and Escape.** When a dialog is opened by `?view=builder` or `?view=runtime` (the
  latter is pre-existing), the first Escape is ignored and the second closes it. Opened from the
  menu, one Escape closes it.
* The frontend suite must run under Node 22 (`node:22` in Docker). Under the host's Node 26 the
  baseline fails 28 tests (a localStorage conflict).

## 6. Rules that held up (keep them)

* Every agent in its own worktree with its own throwaway PG17/Redis containers on 555xx/565xx
  ports. Tests run under `nice -n 15`, one full suite at a time; the full backend suite needs
  about 3 hours on this host, so run it in chunks.
* Never `git stash` in `/home/svskhd8/work/*` worktrees: the production deploy stash lives in the
  shared stash.
* Merging to `main` / `dev02` deploys (the poller runs every minute), so do it only with the
  owner's explicit approval.
* Reproduce a failure on the baseline before calling it pre-existing.
* Mark unknown values as unknown (`null`), never 0.
