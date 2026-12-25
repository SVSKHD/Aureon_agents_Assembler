# Phase 5 handover (from Phase 4, Dynamic AI Agent Builder)

Phase 5 (Agent Observatory) has **not** started. This handover lists what Phase 5 can build on,
what is still blocked, and the open items Phase 4 carries forward.

## 1. State at handover

| | |
|---|---|
| Backend branch | `feat/phase4-agent-builder` (see IMPLEMENTATION_REPORT §1 for commits); **not merged** |
| Frontend branch | `feat/phase4-agent-builder` (`2f677d0`, `bdc8818`, `f000054`); **not merged** |
| Production | `main` `c9c6beb`, `dev02` `5135878`, migration head **0050**. Phase 4 is not deployed. |
| Migration ready | 0052 (`builder` schema). Needs a re-apply of `roles.sql` after it runs. |
| Flags | `BUILDER_ENABLED=false` and `BUILDER_AI_ENABLED=false` by default; builder budget $0 |
| Real AI calls in Phase 4 | 0 |
| Generated code executed | Never |
| Plugins activated | None. The 8 existing draft plugins are untouched. |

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
| B-7 | **Backups leave out new schemas** | `scripts/ops/lib.sh` `OWNED_SCHEMAS=(core audit ai agents trading dhan mt5 github spasta)`: the scheduled `backup.sh` leaves out `orch`, `plugins`, `places` and (after 0052) `builder`. Verified on `c9c6beb`. Pre-deploy backups have been full dumps. | Add the schemas (a reviewed change to `lib.sh`); until then take full dumps before every deploy |
| B-8 | **Production approval-flow validation** | The `builder.workflow` approvals are tested locally only (another person, password re-entered). Production needs a **second approver account**: the requester cannot approve. Before generated-plugin activation, decide a stricter `plugin.version` policy (today the `*` fallback allows self-approval). | First enabled step of the dark launch (runbook) |
| B-9 | **Cross-user artifact retrieval** over the production API | Ownership is tested locally over HTTP (404s, H), not in production | Runbook validation step |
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
