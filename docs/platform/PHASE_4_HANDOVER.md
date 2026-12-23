# Phase 4 handover

**Phase 3 is completed** (2026-12-23). It delivered the secure Python runtime, the sandbox, the DAG workflow engine and the Astra runtime workspace, and is deployed to production (`PHASE_3_DEPLOYMENT_REPORT.md` §9). **Phase 4 has not started** and needs the owner's approval. The Dynamic AI Agent Builder was deliberately not implemented.

## 1. State at handover

| Item | Value |
|---|---|
| Production backend | `main` **ee1be99** (Phase 3 PR #90, closure PR #92 with F-1/F-2, report PRs #91/#93) |
| Production frontend | `dev02` **13feb2d** (PR #137, retry dialog PR #139), release `13feb2d1d9cd` |
| Migrations | head **0049** in production (0045 → 0047 → 0049; 0046 and 0048 were removed). Downgrades keep Phase 3 data (F-2). |
| Sandbox | off (`SANDBOX_ENABLED=false`, no `sandbox` profile, no launcher container). Untrusted plugin execution **disabled**; gVisor **not installed**. |
| Backups and evidence (keep) | `/mnt/spasta-data/backups/predeploy-phase3-20261223T094718Z/` and `/mnt/spasta-data/backups/predeploy-phase3-final-20261223T142348Z/` (dumps, globals, config, web release, screenshots, query output) |
| Rollback images (keep) | `aureon-*:rollback-phase3`, `aureon-*:rollback-p3final`, `aureon-{imaging,coding,music}:running-p3final`, plus the rotating `:rollback` |
| Plugins | 54 versions in the catalogue (45 active built-ins, 9 drafts); no draft activated |

## 2. What Phase 4 can build on

- **Runtime contracts:**
  - `PHASE_3_CONTRACTS.md`: schema, sandbox protocol, policy refusal codes, workflow v2, condition AST, events, runtime API.
  - `PLUGIN_CONTRACT.md` and `EXECUTION_CONTRACT.md` (Phase 2) are still valid.
- **One eligibility decision:** `app/runtime/policy.py` `resolve_policy`. Any new execution path must call it, not reimplement it.
- **One engine:** `orch.tasks` with `engine` set to `sequential` or `graph`. Agent-built workflows should compile to v2 definitions and go through `app/workflows/compiler.py`. They must not get a new scheduler.
- **Imported code path:**
  - `POST /api/v1/plugins/imports` stores a bundle and creates a draft version;
  - then validate, then request-approval (an `ApprovalGate` of kind `plugin.version`);
  - then activate, which needs approval;
  - execution is sandbox-only.

  This is the only legitimate route for generated code: the brief says to execute no AI-generated code outside it.
- **Python-only scope:** `app/ai/python_only.py`. Every new model entry point must call `check_model_call_allowed(label)` as its first statement.

## 3. Open items, by priority

### Needs the owner (sudo or decisions)
1. **gVisor (`runsc`): pending.** The owner runs `scripts/ops/gvisor-owner.sh` (procedure in `PHASE_3_GVISOR_RUNBOOK.md` §0: sudo, a `systemctl reload docker`, no container restart). Until then untrusted plugins are refused on this host, and enabling the sandbox needs a separate approval.
2. **Outstanding security validation** (none of these has been done in production):
   - the untrusted-plugin sandbox under `runsc`: isolation, egress refusal, resource limits and the refusal of a downgrade to in-process;
   - the approval controls end to end (no approvable target exists while untrusted plugins are off);
   - fetching one user's artifact as another user over the API (ownership is only checked in the database so far);
   - a keyboard-only and screen-reader pass of the runtime workspace (F-3, deferred to Phase 6).
3. **Places PR #89:** renumbered to migration 0050, but **must not merge** until its plugin checksum conflicts are resolved. Its edits to `types.py`, `config.py` and `safe_http.py` change the closures of all 45 released built-ins, and its 8 Places plugins are not in `catalogue.lock.json`. Move those edits out of the closure modules and add only the 8 lock entries.
4. **Redis connectivity:** `coding-worker` is only on the `private-ai` network, so it cannot reach `aureon-redis` (`app_settings_report_failed` / `ConnectionError` every 5 min). This predates Phase 3.
5. **Anthropic credential:** the API logs `ai_models_unavailable` (`ai_auth_failed`). The provider rejects the configured credential; configuring a new one needs the owner. Phase 3 made no AI calls.
6. **Server CI gate (TD-07)**: needs sudo.
7. **Restore from dump:** database-level grants are not in `pg_dump`. Re-run `deploy/sql/roles.sql` after a restore and before any downgrade.
8. **Retention windows:** confirm `PLUGINS_EXECUTION_RETENTION_DAYS` and `ORCH_TASK_RETENTION_DAYS` before setting `RETENTION_CLEANUP_ENABLED=true`.

### Engineering debt
1. **The closure lock depends on `app/plugins/contract.py`.** It is in every built-in closure, so any edit to it means new versions of all 45 built-ins.
   - Recommendation: split a small, stable handler-facing API out of `contract.py`.
   - Also: `document.spreadsheet.text@1.0.0` depends on `app.core.config` through `app.services.chat_attachments`; decouple it.
2. **Approvals in graph runs:** the compiler rejects `approval_required` plugins. Phase 4 needs a step-approval flow on the graph path, with `approved` passed to `resolve_policy`.
3. **Sandbox gaps:**
   - Import validation cannot run tests yet (`app.state.sandbox_runner` is not set in the API process; it fails closed).
   - There is no secret broker; `secret_provider` is unset, so secret-using sandbox plugins are refused.
   - Sandbox plugins are stdlib-only.
   - There is no egress proxy, so all network policies other than none are refused.
4. **SR-08 (fixed):** the python-only scope follows raw threads and thread pools. A thread started inside a python-only step keeps refusing model calls for its whole life; do not start long-lived shared threads from plugin steps.
5. **SR-06c (fixed):** tampering with the violation channel is itself a violation. The audit hook's decision logic still runs in the plugin's address space (defense in depth only; the container is the boundary).
6. **Budgets:**
   - `budget_used` has no wall-time counter, so the UI never shows `max_wall_seconds`;
   - `budget_used` accumulates across `retry_run`;
   - the `budget` keys (`max_*`) and the `budget_used` keys differ.
7. **In-process cancellation:** a handler thread cannot be interrupted; it is fenced off and abandoned after 5 s.
8. **Minor:** sandbox `timings.remove_ms` is lost; event details still show `worker_id` to owners; `ai_tokens` does not include cache tokens.
9. **Inherited:** the P2-D items listed in `PHASE_3_HANDOVER.md`; the `coding-mount-check` false positive; `alembic check` drift on the `trading.instruments` indexes (it is on baseline too).

### Frontend
- **Approval links** go to the inbox, not to the specific request.
- **Browser check:** done on production (desktop and iPhone 13, signed in as `user`); see the deployment report §8 and §9.
- **Unused fields:** the typed backend fields `side_effects`, `policy_violations` and the step `sandbox_id` are not shown yet.

## 4. Working rules that held up (keep them)

- Work in isolated worktrees; never `git stash`; the production `stash@{0}` must stay intact.
- Merging to `main` or `dev02` is a production deploy.
- Use throwaway PG17/Redis containers on 555xx/565xx ports and run tests under `nice -n 15`. Load briefly reached 9 when three agents' suites overlapped, but production containers stayed healthy.
- After every merge, run `python -m app.plugins.closure --check`. CI enforces it now.
- After an API change, regenerate the frontend types (`npm run api:gen`) from `scripts/export_openapi.py`.
