# Phase 3 handover

Phase 2 is validated locally on `feat/phase2-plugin-registry`. **Nothing is deployed.** The
Phase 1 stabilization changes and migration 0040 are also still undeployed: Phase 2 builds on
them. Phase 3 (per [11-roadmap.md](11-roadmap.md)) must not start until the owner approves.

## 1. What Phase 3 consumes as is (no redesign)

| Contract | Where | How Phase 3 extends it |
|---|---|---|
| `PluginSpec` + `contract_problems` | app/plugins/contract.py:166, :211 | Add `ExecutionMode.sandbox` execution. Imported and AI-generated specs are already *required* to be `sandbox` with no handler (:233-237), so new creation methods need no contract change. |
| Lifecycle state machine | contract.py:105 `LIFECYCLE_MOVES`; trigger `plugins.forbid_version_mutation` (0041) | Add a validation pipeline (draft → validated → approved) that writes `test_evidence`. The transitions and audit already exist (`registry.transition`, registry.py:263). |
| Registry sync and exact-version resolution | registry.py:147 `sync_catalogue`, :361 `parse_ref` | Register non-builtin versions by the same path. Immutability and checksum conflict refusal stay as they are. |
| Eligibility | registry.py:318 `check_eligible` | Phase 2 requires builtin trust, builtin creation and `inproc` mode. Phase 3 relaxes the mode and trust checks *for sandbox mode only*. |
| Execution contract | contract.py:330 `ExecutionRequest`, :354 `ExecutionResult`; executor.py:374 `execute` | A sandbox adapter implements the same request → result mapping. Idempotency, ref resolution, size limits, redaction, guarded finish and the trace hooks (executor.py:101 `Hooks`) are adapter-independent. |
| Orch integration | task_store.py:49 `PLUGIN_AGENT_ID`, :96 `PluginStepInput`, :108 `STEP_REF_RE`; task_runner.py `run_plugin_step` | A plugin step is already an ordinary orch step: leases, retries, approvals and recovery all apply. |
| Workflow definitions | app/plugins/workflows.py:45 `WorkflowStep`, :59 `WorkflowDefinition`, :138 `create_version`, :210 `start_run`; tables `orch.workflows`, `orch.workflow_versions` (0042) | Phase 3's DAG compiler adds fields to the definition (depends_on, conditions, optional, checkpoints; see [04-workflow-engine-spec.md](04-workflow-engine-spec.md)) as a new definition schema version. Stored versions are immutable (trigger) and keep their sha256. |
| Durable trace | `orch.task_events` trace columns (0042), `plugins.executions` (0041), `ai.usage` attribution (0043) | Spans and hash chaining ([05-agent-observatory-spec.md](05-agent-observatory-spec.md)) can be derived from `event_uuid` / `parent_event_uuid` / `correlation_id` without changing the schema. |
| AI attribution | app/plugins/context.py `ai_purpose()` and `TraceContext`; app/ai/budget.py `attribution()` | AI-assisted plugin steps declare `ai_usage="optional"/"required"` and bind a purpose. Attribution is then automatic. |
| Metrics | app/plugins/metrics.py `summary` | Every metric is computed from durable rows, so new execution modes are counted with no change. |
| Frontend contracts | astra `src/services/{plugins,workflows,observatory}.ts`, `src/features/observatory/contracts.ts` | Studio and Observatory UI can bind to these typed services and `LoadState`. |

## 2. Fixed constraints Phase 3 must respect (or change deliberately)

- **Step timeout ≤ lease − 15 = 105 s** (whole-task lease `ORCH_TASK_LEASE_SECONDS=120`). The
  effective step timeout is min(step, plugin limit, 105). Longer work needs lease renewal (planned in
  [04-workflow-engine-spec.md](04-workflow-engine-spec.md)) or a worker-mode plugin.
- **At most 10 steps per task (`ORCH_TASK_MAX_STEPS`), run sequentially.** Workflow
  definitions are validated against this cap.
- **The orch step output is capped at 8 KB.** Full plugin outputs live in `plugins.executions`.
  Steps pass data by reference (`step:<n>[.path]` → `exec:<uuid>[.path]`), restricted to the
  same user and the same correlation.
- **Plugin steps that need approval are refused in Phase 2** (`approval_required`). Phase 3 must
  route them through the existing `ApprovalGate` (kind `orch.step`, task_store.py:685-710)
  rather than add a new approval engine.
- **Never execute imported or AI-generated Python in-process.** The contract enforces this; keep
  it that way.

## 3. Open items carried into Phase 3

See the technical-debt table in [PHASE_2_IMPLEMENTATION_REPORT.md](PHASE_2_IMPLEMENTATION_REPORT.md#remaining-technical-debt).
The ones that are Phase 3 work by design:
- sandbox execution with hard CPU/memory limits (in-process timeouts abandon the thread);
- a checksum over the handler's whole module closure;
- a plugin approval flow;
- a "stop" side-effect class (`orch.freefall.task.cancel`);
- a regex engine with timeouts;
- scheduling `purge_old_executions`.

## 4. Deployment prerequisites (owner decision, not Phase 3 work)

1. Approve and deploy Phase 1: backend merge, recreate the research worker, frontend merge. See
   `docs/ops/phase1-stabilization-runbook.md`.
2. Phase 2 deploy needs migrations **0041 → 0042 → 0043** after 0040. All three are additive.
   They round-trip down to 0040, and the Phase 1 code passes its DB tests on the 0043 schema, so
   rolling back code without downgrading the schema is safe (see
   [PHASE_2_TEST_REPORT.md](PHASE_2_TEST_REPORT.md)).
3. Optional, recommended first: install the TD-07 CI gate (`docs/ops/test-baseline.md`) and
   enable GitHub branch protection on `main`.
