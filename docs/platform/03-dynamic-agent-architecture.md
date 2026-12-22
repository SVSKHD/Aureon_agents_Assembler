# 03 — Dynamic agent architecture (PROPOSED unless marked)

## 1. Layers
```
 Astra (chat / voice / Studio)                       ← humans control
   │ intent, approvals, edits
 Workflow Builder (AI, optional)  ──► Capability search (registry) ──► gap? ──► Capability Generator (AI, sandbox, approval)
   │ emits WorkflowDefinition (JSON, no code)
 Workflow Compiler (Python, deterministic) ─ validates, resolves plugin versions, type-checks edges, computes plan hash
   │ WorkflowVersion (immutable, sha256)
 Workflow Runtime = orch.* engine extended (04)       ← Python executes
   │ step → PluginDispatcher → handler (in-process | worker | sandbox)
 Plugins (registry, typed contracts)                  ← AI builds (new ones), humans approve
 Trace store (orch.task_events + spans + ai.usage attribution) → Agent Observatory (05)
```
No second engine, approval system, agent registry or backtester is introduced. Every box maps to existing code:
runtime = `orch.*` (`app/orchestrator/task_store.py`); approvals = `ApprovalGate` (`app/services/approvals.py:457`);
agent catalogue = `CentralRegistry` (`app/orchestrator/registry.py:367`) + heartbeat rows; AI = `ClaudeGateway`.

## 2. Plugin registry
### 2.1 Contract (generalises `ActionSpec`, VERIFIED at `actions.py:43`)
```python
class PluginSpec(BaseModel):          # app/plugins/contract.py (new)
    id: str                          # "research.backtest.run"
    version: str                     # semver; (id, version) immutable once approved
    kind: Literal["det", "io", "write", "ai", "control"]
    input_model: type[BaseModel]     # pydantic, extra="forbid" (same rule as ActionSpec)
    output_model: type[BaseModel]
    idempotent: bool
    approval_required: bool          # forced True for kind="write"
    scopes: frozenset[str]           # ⊆ caller token scopes (task_store.py:183-226 check reused)
    timeout_seconds: int             # ≤ lease − margin, or step uses lease renewal (04 §5)
    resources: ResourceLimits        # cpu, mem_mb, wall_s, net: none|allowlist, fs: none|ro|scratch
    execution: Literal["inproc", "worker", "sandbox"]
    origin: Literal["builtin", "wrapped", "generated"]
    ai_usage: Literal["none", "optional", "required"]   # feeds dependency reduction (06)
    replaces_ai_signature: str | None                   # set when a det plugin supersedes an AI op
    handler: Callable[[Ctx, BaseModel], Awaitable[BaseModel]]   # builtin/wrapped only
```
`Outcome` and the error vocabulary (`tasks.py:62-64`: unreachable, not_configured, timeout, upstream_error, …)
become the plugin result contract unchanged, so retry rules (`tasks.py:81-110`) apply to plugins as-is.

### 2.2 Storage
Code plugins are registered at import (like `ACTIONS` today) **and** mirrored into `plugins.plugin_versions`
(08) with content hash, schemas (JSON Schema exported from pydantic), limits, status
(`draft|validated|approved|revoked`), approver, test report id. Generated plugins exist only in the DB + artifact
store, and are loadable only into the sandbox runtime.

### 2.3 Adapters for existing registries (no rewrites; consolidation audit in 01 §4)
| Existing | Adapter |
|---|---|
| orch `ACTIONS` (3) | registered 1:1 (`execution=worker`, handler = current `_dispatch` branch) |
| AI `Tool`s (21, `ai/tools/registry.py`) | JSON-schema → pydantic model at load; write tools keep draft→approval |
| scheduler `TASKS` (33) | `kind=det/io`, `execution=inproc` inside the scheduler worker; cron rows become triggers |
| `strategies.REGISTRY` | `research.strategy.<code_ref>` plugins with params schema |
| approval `ExecutorRegistry` | stays the approval executor registry; plugins with `approval_required` reference a kind |

### 2.4 Capability discovery
`GET /api/v1/plugins?capability=&kind=&q=` over id, description, input/output schema field names, tags, and a
**capability vocabulary** (e.g. `ohlc.load`, `html.extract`). The AI builder may only call this search and the
compiler; it never sees handler code. Ranking: exact capability tag > schema compatibility > text match > reuse count.

## 3. Declarative workflow definition
```yaml
id: research.daily_gold_review        # stable
version: 3                            # compiled → workflow_versions row, sha256 of canonical JSON
trigger: {cron: "15 3 * * 1-5", tz: Asia/Kolkata}     # or manual | event
inputs: {symbol: {type: string, default: XAUUSD}}
budget: {max_ai_usd: 0.20, max_ai_calls: 2, max_wall_s: 900}
steps:
  - id: load   ; uses: data.candles.load@1   ; with: {symbol: "${inputs.symbol}", tf: M30, bars: 5000}
  - id: detect ; uses: ta.detect.structure@1 ; with: {bars: "${load.bars}"}
  - id: bt     ; uses: research.backtest.run@2 ; with: {...}; after: [detect]
  - id: review ; uses: ai.claude.review@1 ; when: "${bt.trades} >= 30" ; optional: true
               ; purpose: "classify setup validity/timing"; replaceable_by: ta.classify.setup@?
  - id: publish; uses: artifact.save@1 ; after: [bt, review]; approval: none
```
Rules: expressions are a tiny safe grammar (`${step.field}`, comparisons, `and/or/not`) evaluated by Python — no
`eval`. `parallel` = steps without mutual `after` edges. Loops are bounded (`foreach` with `max_items`). Every
`ai` step must declare `purpose`; `optional: true` lets the run succeed when it is skipped or the AI budget is exhausted.

## 4. Workflow compiler (Python, deterministic)
1. Parse & schema-validate the definition. 2. Resolve each `uses` to an **approved** plugin version (revoked → error).
3. Type-check bindings: referenced output field exists and JSON-Schema-compatible with target input.
4. Build DAG, reject cycles, compute topological levels. 5. Check scopes ⊆ owner's scopes, budgets ≤ policy caps,
`write` steps have approval. 6. Emit plan JSON + sha256 → `orch.workflow_versions`. Same input → same hash (test).

## 5. Dynamic AI workflow builder (Phase 4)
Input: user intent (chat/voice). Loop: (a) search registry; (b) **compose** a definition from existing plugins;
(c) compile; on errors feed compiler messages back (max 3 rounds); (d) if a capability is missing, emit a
`CapabilityRequest` (desired input/output schema + examples) — not code; (e) show the plan diff to the human.
Codegen happens only via the Capability Generator: AI writes a plugin package → static checks → sandbox tests →
human approval → `approved` (07 §5). Every builder AI call is a traced `ai` span with purpose `workflow.compose` or
`capability.generate`.

## 6. Runtime
`PluginDispatcher` replaces the hard-coded `_dispatch` (`app/orchestrator/task_runner.py:148-164`, VERIFIED):
`inproc` (pure det plugins, in orchestrator worker), `worker` (existing domain workers via the queue table/Redis wake,
e.g. research, imaging), `sandbox` (07). Parallelism: step-level claims (04 §3). Deterministic workflows never touch
the gateway; enforced by test: running a det-only workflow with `ClaudeGateway` patched to raise must succeed.

## 7. Key decisions
| # | Decision | Reason |
|---|---|---|
| D1 | Extend `orch.*`; `agents.scheduled_jobs` becomes a trigger only | most complete engine (01 §4.3) |
| D2 | Plugin = evolved `ActionSpec`, pydantic typed | already enforced by `create_task` |
| D3 | `audit.approval_*` is the only approval system; `ai.approvals` folded in | richer, hash-chained (01 §4.2) |
| D4 | AI emits JSON definitions, never runtime code, except via the generator + sandbox | humans/Python stay in control |
| D5 | Tracing (05) ships before the builder | every AI call attributable from day one |
| D6 | `trading.market_candles` canonical bars; research indicators canonical; frozen V1.6.3 untouched | 01 §4.5–4.6 |

## 8. Phase 2 status (branch `feat/phase2-plugin-registry`)
What now exists in code vs what stays planned. Details and `path:line` evidence:
[PLUGIN_CONTRACT](PLUGIN_CONTRACT.md), [PLUGIN_REGISTRY](PLUGIN_REGISTRY.md),
[EXECUTION_CONTRACT](EXECUTION_CONTRACT.md), [EXECUTION_TRACING](EXECUTION_TRACING.md),
[AI_INVOCATION_ATTRIBUTION](AI_INVOCATION_ATTRIBUTION.md), [SHARED_CAPABILITY_CATALOG](SHARED_CAPABILITY_CATALOG.md).

| Planned here | Phase 2 reality |
|---|---|
| §2.1 `PluginSpec` (pydantic, `kind`) | Exists as a frozen dataclass `app/plugins/contract.py:166` with determinism / side_effect / execution_mode / security / provenance instead of `kind`; invalid specs cannot be constructed (`contract_problems`, :211) |
| §2.2 storage | `plugins.plugins`, `plugins.plugin_versions` (immutable, trigger), `plugins.executions` (migration 0041). No `plugin_usage` aggregate table: usage is computed from executions (`app/plugins/metrics.py`) |
| §2.3 adapters | `ACTIONS` described as `orch.*` worker-mode plugins (registered `draft`, still run by the orch worker); research/document code wrapped as in-process built-ins (`app/plugins/adapters/`). Agent registry, scheduler `TASKS`, AI tool registry stay separate (PLUGIN_REGISTRY §10) |
| §2.4 discovery | Deterministic filters + JSON-schema compatibility + total order (`app/plugins/discovery.py`); no embeddings, no LLM |
| §3 declarative workflow | Minimal: a linear list of steps pinned to exact `active` versions, `step:<key>` refs to earlier steps (`app/plugins/workflows.py:45-73`); immutable `orch.workflow_versions` (migration 0042) |
| §4 compiler (DAG, conditions, plan hash) | Not built (Phase 3). Phase 2 validates at publish time (`validate_definition`, workflows.py:85) and stores a sha256 of the canonical definition |
| §5 AI builder | Not built (Phase 4) |
| §6 runtime / `PluginDispatcher` | No dispatcher: `task_runner.run_action` sends `agent_id="plugins"` steps to the in-process executor (`task_runner.py:81-92`); `worker` and `sandbox` modes are not executable (`execution_mode_unavailable`) |
| Generated/imported plugins | Contract allows them only as `sandbox` with no handler; never executable in Phase 2 |
