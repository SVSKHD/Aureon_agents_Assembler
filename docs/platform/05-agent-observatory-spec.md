# 05 — Agent Observatory specification

Goal: every workflow is visible in Astra; every AI invocation is linked to its workflow, run and step, with
purpose, model, provider, tokens, cost, and whether it can be removed. **Tracing ships (Phase 2) before any dynamic
AI generation (Phase 4).**

## 1. Gaps today (VERIFIED)
* `ai.usage` (`app/models/ai.py:161-193`) has agent, budget, model, conversation_id, provider request id, tokens,
  cost, latency — **no user, task, step, trace or purpose**.
* Claude CLI runs (`app/integrations/claude_cli.py`, used by `services/claude_review.py`) record **no usage row**.
* Ollama coding/repair calls record nothing (local, no cost).
* `AiAnalysis.model` stored the configured model (`app/agents/research/ai.py:131`) — fixed on the Phase 1 branch.
* `orch.task_events` has no trace/span ids; FE activity timeline was built from browser-local `ws.log` (fixed on FE branch, see 09).

## 2. Trace model (PROPOSED)
* `trace_id` (uuid) per run; created at trigger (chat turn, cron, API). Propagated via a `contextvars` `TraceCtx`
  (trace_id, span_id, task_id, step_id, workflow_version_id, plugin_id@version, user_id, purpose).
* Span = one unit with start/end: run, step attempt, plugin call, AI call, tool call, approval wait, sandbox exec.
  Stored in `obs.spans` (08); `orch.task_events` remains the authoritative state log and references `span_id`.
* `gateway.call` and `HttpTextProvider` take `CallContext` (from `TraceCtx`) instead of more kwargs; they write the
  new `ai.usage` columns. Calls without context are allowed only for chat and are tagged `purpose="chat"`.
* Claude CLI wrapper writes a usage row (`outcome`, latency, model; cost `null` + `cost_known=false`).

## 3. What is tracked per item
| Item | Source of truth |
|---|---|
| Agent identity | manifest id (`CentralRegistry`) + heartbeat row (`agents.agents`) |
| Workflow id/version | `orch.workflow_versions` |
| Plugin id/version | `task_steps.plugin_id/plugin_version`, `plugins.plugin_versions` |
| Steps, status, retries, errors | `orch.task_steps`, `orch.task_events` |
| Python inputs/outputs | step `input`/`output` jsonb (redacted via existing redaction, size-capped; large → artifact ref) |
| AI purpose / model / provider / tokens / cost / duration | `ai.usage` + new columns (`purpose`, `provider`, `task_id`, `step_id`, `trace_id`, `span_id`, `workflow_version_id`, `plugin_id`, `optional`, `prompt_hash`, `cost_known`) |
| Resource usage | sandbox exec stats (cpu_ms, max_rss, wall) in span attrs; worker container stats via existing `runtime-collector` |
| Human approval | `audit.approval_requests/events` linked by `approval_request_id` on the step |
| Optional AI ops | `task_steps.optional` + `ai.usage.optional` |
| Plugin reuse | `plugins.plugin_usage` daily aggregate (calls, workflows using, success rate) |
| Deterministic replacement candidates | `obs.ai_operation_signatures` (06) |

## 4. Observatory API (PROPOSED, `/api/v1/observatory`)
`GET /runs?workflow=&status=&since=` · `GET /runs/{task_id}` (steps, events, spans tree, approvals, AI calls, cost) ·
`GET /runs/{task_id}/stream` (SSE from events, same pattern as `approval_stream.py`) · `GET /ai/calls?trace_id=&purpose=` ·
`GET /ai/summary?group_by=workflow|plugin|purpose|model&period=` · `GET /plugins/{id}/usage` ·
`GET /ai/replacement-candidates`. Read-only, owner-scoped; admin sees all. Existing `/api/ai/usage` stays and is
finally consumed by the FE (cost analytics).

## 5. UI (see 09)
Run list → run detail with a DAG (status per node from events only), timeline, AI badge per step showing
*why* (purpose), *what* (model/provider/tokens/cost), *optional?*, *replaceable by* (plugin candidate). An "AI share"
gauge per workflow: AI cost / total, AI steps / steps.

## 6. Acceptance
* 100 % of `ai.usage` rows created by workflows have `task_id`, `step_id`, `trace_id`, `purpose` (DB check + test).
* Claude CLI calls produce usage rows. * A run detail page renders exclusively from API data (FE test with mocks that
  omit a field → shows "unknown", never "ok"). * SSE reconnect resumes from last `seq`.

## 7. Phase 2 status (branch `feat/phase2-plugin-registry`)
Implemented differently from §2: there is no `obs.spans` table and no `span_id`. The trace root is
`orch.tasks.correlation_id`; `orch.task_events` gained `event_uuid` / `parent_event_uuid` /
`correlation_id` / `execution_id` / plugin id+version / `status` / `duration_ms` (migration 0042), and
`plugins.executions` is the per-attempt record. `ai.usage` gained provider, response_model,
tokens_known / cost_known, trace ids, purpose / necessity / category (migration 0043); Claude CLI runs
now write a usage row (record-only, not budgeted). Details: [EXECUTION_TRACING](EXECUTION_TRACING.md),
[AI_INVOCATION_ATTRIBUTION](AI_INVOCATION_ATTRIBUTION.md).

Implemented API subset (`app/api/v1/observatory.py`, read-only; own rows, admin sees all, else 404):

| Planned (§4) | Implemented |
|---|---|
| `GET /runs?workflow=&status=&since=` | `GET /runs?workflow_id&status&all&limit&offset` (no `since`) |
| `GET /runs/{task_id}` | `GET /runs/{run_id}`: steps, events, executions, AI calls + totals (no span tree, approvals inline only as events) |
| `GET /runs/{task_id}/stream` (SSE) | not built |
| `GET /ai/calls?trace_id=&purpose=` | `GET /ai-calls?purpose&category&provider&run_id&execution_id&correlation_id&since&until` |
| `GET /ai/summary?group_by=` | `GET /analytics` (python-only vs AI-assisted, by purpose/category, known cost + unknown count, estimated avoided calls, failures, p50/p95) |
| `GET /plugins/{id}/usage` | `GET /api/v1/plugins/usage?plugin_id=` |
| `GET /ai/replacement-candidates` | not built (Phase 5) |
| — | added: `GET /traces/{correlation_id}`, `GET /executions`, `GET /executions/{id}` |
