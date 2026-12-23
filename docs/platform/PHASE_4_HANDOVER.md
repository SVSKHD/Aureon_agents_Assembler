# Phase 4 handover

Phase 3 delivered the secure Python runtime, the sandbox, the DAG workflow engine and the Astra runtime workspace. **Phase 4 has not started** and needs the owner's approval. The Dynamic AI Agent Builder was deliberately not implemented.

## 1. State at handover

| Item | Value |
|---|---|
| Backend branch | `feat/phase3-runtime` (local only, not pushed), from `main` 9d1edb2 |
| Frontend branch | `feat/phase3-runtime-workspace` (local only, not pushed), from `dev02` 16287a8 |
| Migrations | 0045 → 0047 → 0049 (revisions 0046 and 0048 were removed). Not applied to production. |
| Production | unchanged: `main` 9d1edb2, `dev02` 16287a8, head 0044 |
| Sandbox | off (`SANDBOX_ENABLED=false`, compose profile `sandbox`). Dev image `aureon-sandbox:dev` = `sha256:d5de43a4…0cdc` |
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
1. **gVisor (`runsc`)**: the installation and the `daemon.json` change need sudo; the exact procedure is `PHASE_3_GVISOR_RUNBOOK.md` (a `systemctl reload docker`, no container restart). Until it is installed, untrusted plugins are refused on this host, and `SANDBOX_MIN_ISOLATION_UNTRUSTED` can only be `runsc`.
2. **Server CI gate (TD-07)**: needs sudo.
3. **Deployment approval** for Phase 3 (`PHASE_3_DEPLOYMENT_RUNBOOK.md`), and separately for enabling the sandbox.
4. **Retention windows:** confirm `PLUGINS_EXECUTION_RETENTION_DAYS` and `ORCH_TASK_RETENTION_DAYS` before setting `RETENTION_CLEANUP_ENABLED=true`.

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
- **No browser check yet:** the runtime workspace has not been checked in a browser against a deployed backend, on mobile or desktop. Do it at Stage 2 of the deployment.
- **Unused fields:** the typed backend fields `side_effects`, `policy_violations` and the step `sandbox_id` are not shown yet.

## 4. Working rules that held up (keep them)

- Work in isolated worktrees; never `git stash`; the production `stash@{0}` must stay intact.
- Merging to `main` or `dev02` is a production deploy.
- Use throwaway PG17/Redis containers on 555xx/565xx ports and run tests under `nice -n 15`. Load briefly reached 9 when three agents' suites overlapped, but production containers stayed healthy.
- After every merge, run `python -m app.plugins.closure --check`. CI enforces it now.
- After an API change, regenerate the frontend types (`npm run api:gen`) from `scripts/export_openapi.py`.
