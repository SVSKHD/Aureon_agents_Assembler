# AI invocation attribution (Phase 2)

Source of truth: migration `alembic/versions/20261223_0043_ai_usage_attribution.py`,
`app/plugins/context.py` (`TraceContext`, `ai_purpose`), `app/ai/budget.py` (the usage store),
`app/ai/gateway.py` (Claude API), `app/ai/providers/base.py` (Gemini/OpenAI),
`app/integrations/claude_cli.py` (Claude CLI), `app/ai/attribution.py` (`ai_usage_for`,
`forbid_model_calls`), `app/plugins/metrics.py`. Goal: every AI call says **where** it came from
(trace ids) and **why** it happened (purpose, necessity, category), and an unknown number is never
recorded as zero.

Short refs: `budget.py`, `gateway.py`, `attribution.py`, `providers/*.py` are under `app/ai/`; `context.py`, `executor.py`, `metrics.py` under `app/plugins/`; `claude_cli.py` is `app/integrations/claude_cli.py`; `observatory.py` is `app/api/v1/observatory.py`; `0043:` = the migration file. Line numbers verified at a205c51.

## 1. `ai.usage` columns added in 0043

| Column | Type | Default / null | Constraint |
|---|---|---|---|
| `provider` | varchar(16) | `'anthropic'` | CHECK `anthropic, gemini, openai, claude_cli, ollama` (0043:71-73) |
| `response_model` | varchar(64) | NULL | model id the provider says answered |
| `tokens_known`, `cost_known` | bool | `true` | false = unknown, never a silent zero |
| `correlation_id`, `run_id`, `step_id`, `execution_id` | uuid | NULL | no FK |
| `workflow_id` varchar(100), `workflow_version` int | | NULL | |
| `purpose` | varchar(40) | `'unspecified'` | CHECK 10 values (0043:27-31, :58) |
| `necessity` | varchar(16) | `'required'` | CHECK `required, optional, user_requested, replaceable` (:59-64) |
| `category` | varchar(16) | `'other'` | CHECK `workflow, chat, research, devops, kratos, other` (:65-70) |
| `retry_count` | smallint | `0` | |
| Indexes | | | `(execution_id)`, `(run_id)`, `(correlation_id)`, `(purpose, at)` (:74-77) |

Columns are listed at 0043:33-48; existing rows get provider `anthropic` and purpose
`unspecified` through the defaults (0043:6). Additive: the previous image's INSERTs keep
working. The ORM mirrors the constraints (`app/models/ai.py:182-195`).

## 2. How `TraceContext` feeds attribution

1. The executor binds a `TraceContext` around each plugin handler (executor.py:557-573), and the
   orch bridge binds one around each plugin step (task_runner.py:310-322). It lives in a
   `contextvars.ContextVar` (context.py:75-90); `asyncio.to_thread` copies it into the handler
   thread (executor.py:360).
2. `ai_purpose(purpose, necessity, category=None)` (context.py:102-114) adds an `AiAttribution`
   to the current context (or a new one with a fresh correlation id). Default category:
   `workflow` when the context has a `run_id`, else `other` (:110).
3. The usage store reads the context at reservation/record time: `attribution(provider)`
   (budget.py:160-182) → correlation, workflow, run, step, execution ids, `retry_count`,
   purpose/necessity/category. No context → no ids, `unspecified` / `required` / `other`. A
   bound run without a declaration → `unspecified` / `required` / `workflow` (budget.py:167-169).

So an AI call made anywhere below a plugin step is attributed to that step without threading ids
through signatures (context.py:4-7). Evidence: `tests/test_ai_attribution_unit.py:87`, `:110`,
`:120`; `tests/test_ai_attribution_db.py:65`, `:102`.

## 3. Requested vs response model

`model` stays the **requested** model, which pricing keys on (`app/ai/pricing.py:54-67`);
`response_model` is what the API reports: Claude `msg.model` (gateway.py:350), Gemini/OpenAI
`answered_by` (providers/base.py:346, :357, :363), Claude CLI `modelUsage` from its JSON envelope
(claude_cli.py:304). Evidence: `tests/test_ai_attribution_unit.py:140`, `:214`, `:226`.

## 4. `tokens_known` / `cost_known`

| Case | Row | Where |
|---|---|---|
| Normal answer (incl. a model refusal, outcome `refused`) | real tokens and cost, both known | gateway.py:337-351 |
| Error before a response | outcome `error`, tokens 0 and **cost $0 (existing behaviour kept)**, both flagged unknown | gateway.py:363-369 |
| Cancelled stream | cost = the reserved worst case, both unknown | gateway.py:352-362 |
| Provider stream without usage / provider error | unknown | providers/base.py:347-364 |
| CLI run | tokens known iff the envelope has `output_tokens`; cost known iff `total_cost_usd`; timeout/exit≠0/`is_error` → outcome `error` | claude_cli.py:276-307 |
| Reservation not yet settled (`outcome='reserved'`) | treated as unknown by every report | attribution.py:98-103; metrics.py:207 |

Readers never fold unknowns into zero: `ai_usage_for` sums tokens only over known, settled rows
and counts the rest in `unknown_count` (attribution.py:96-157); observatory rows return `null`
tokens/cost when unknown (observatory.py:103-130). Evidence:
`tests/test_ai_attribution_unit.py:153`, `:164`, `:178`, `:237`, `:248`, `:335`, `:346`.

## 5. Providers

| Writer | `provider` | Budget path |
|---|---|---|
| Claude gateway | `anthropic` (store default, budget.py:215; gateway does not pass one, gateway.py:305-312) | reserve worst case → settle |
| Gemini gateway (`id = "google"`, providers/gemini.py:28) | `gemini` via alias `{"google": "gemini"}` (budget.py:125, :133-137) | reserve → settle |
| OpenAI gateway (`id = "openai"`) | `openai` | reserve → settle |
| Claude CLI | `claude_cli` (claude_cli.py:179) | **record-only**: one finished row via `store.record` (budget.py:291-315), budget `reserve` (claude_cli.py:180), no reservation, no cap check |
| `ollama` | allowed by the CHECK; no `ai.usage` writer for it exists in Phase 2 code | — |

An unknown provider name raises before the budget lock (`usage_provider`, budget.py:133-137, :266).

**Why the CLI is unbudgeted** (`UNBUDGETED_PROVIDERS = {"claude_cli"}`, budget.py:126-130;
claude_cli.py:24-31): its model and token count are not known before it runs, so there is no
honest worst case to reserve; a refusal would change when reviews run; and it runs on the owner's
subscription, so `total_cost_usd` is an API-price *equivalent*, not billed spend. Counting it
would use up the `reserve` budget that scheduled reports depend on. It is stored (`cost_usd`,
`cost_known`) for attribution, and `spend()` excludes it (budget.py:239-249; memory store
:328-335). Evidence: `tests/test_ai_attribution_db.py:125`, `tests/test_ai_attribution_unit.py:624`.

## 6. Call sites and declared purpose (`grep -rn "ai_purpose(" app/`)

| Call site | Function | Purpose | Necessity | Category |
|---|---|---|---|---|
| `app/ai/chat.py:204` | `route` (router model) | human_reasoning | user_requested | chat |
| `app/ai/chat.py:342` | `turn` (user chat turn, tool loop `app/ai/loop.py:200`) | human_reasoning | user_requested | chat |
| `app/ai/chat.py:340` | `turn` with agent `report` (scheduled daily/weekly report) | other | required | other |
| `app/ai/chat.py:425` | `text_turn` (provider stream) | human_reasoning | user_requested | chat |
| `app/ai/voice.py:29` | `chat_stream` (spoken command the grammar could not place) | human_reasoning | user_requested | chat |
| `app/ai/assist.py:267` | `_ask` (AI assist action) | human_reasoning | user_requested | chat |
| `app/services/claude_review.py:422` | `review` (Claude CLI PR review) | code_review | user_requested | devops |
| `app/music/recommend.py:482` | `_ai_rerank` (optional re-rank of a deterministic order) | other | optional | other |
| `app/agents/research/ai.py:118` | `explain` (signal/backtest explanation) | research_review | optional | research |
| `app/api/v1/kratos_ai.py:225` | `complete` (KRATOS lab route) | research_review | required | kratos |

No Phase 2 plugin declares or makes an AI call: every built-in has `ai_usage="none"`
(SHARED_CAPABILITY_CATALOG.md). Purposes `requirement_interpretation`, `workflow_generation`,
`capability_generation`, `unstructured_interpretation`, `error_diagnosis` are defined
(context.py:23-33) for Phase 3+ callers and have no call site yet. Evidence:
`tests/test_ai_attribution_unit.py:421-529`.

## 7. Necessity flags (context.py:36-40)

`required` (the feature cannot work without it), `optional` (a deterministic result already
exists; AI adds to it), `user_requested` (a person explicitly asked), `replaceable` (a
deterministic implementation is plausible; no call site uses it yet). Feeds Phase 5's
replacement-candidate analysis (PROPOSED, [06](06-ai-dependency-reduction.md)).

## 8. Budgets and pricing

Unchanged in logic: worst-case reservation under one advisory lock, the monthly cap and per-agent
caps (`refusal`, budget.py:68-87), pricing (`app/ai/pricing.py`, not modified on this branch).
The only budget change is that `spend()` leaves out `UNBUDGETED_PROVIDERS` (budget.py:244).
A budget refusal raises before any row is written (budget.py:269-271), so it is not an
`ai.usage` row. Outcome `refused` on a row means the **model** declined (`stop_reason ==
"refusal"`, gateway.py:340-342): a real, billed call.

## 9. `ai_usage_for` and `forbid_model_calls` (app/ai/attribution.py)

| API | Behaviour | Line |
|---|---|---|
| `ai_usage_for(db, execution_id=, run_id=, correlation_id=)` | all given ids must match (at least one required); returns calls (every row, incl. `reserved` and `refused`), known tokens, known cost, `unknown_count`, `unknown_cost_usd`, `by_purpose`, `by_provider` | :71-157 |
| used by the executor | `plugins.executions.ai_calls` / `python_only` at finish and on abandon | executor.py:224-225, :718-719, :907-908 |
| `forbid_model_calls()` | context manager patching every model entry point (`ClaudeGateway.call`, `HttpTextProvider.stream`, the Anthropic SDK message endpoints, `ClaudeCLI.run`; not `--version`) to raise `AssertionError` and count attempts, even if a caller swallows the exception | :177-229 |

Evidence: `tests/test_ai_attribution_db.py:148`, `tests/test_ai_attribution_unit.py:567`, `:612`.

## 10. Metrics (`app/plugins/metrics.py`, `GET /api/v1/observatory/analytics`)

| Metric | Definition | Line |
|---|---|---|
| python-only execution | finished (`status NOT IN ('refused','running')`) and `NOT EXISTS (SELECT 1 FROM ai.usage u WHERE u.execution_id = e.id)` — recomputed at query time, not the at-finish `python_only` column | :81-85 |
| AI-assisted | finished and `EXISTS` such a row | :85 |
| AI dependency ratio | `ai_assisted / ran`, `ran` = finished executions (`status NOT IN ('refused','running')`); None when nothing finished | :115-118, :294 |
| AI calls / tokens / cost by purpose, category (and provider) | every row, including model refusals (`outcome = 'refused'` is a real, billed call); tokens summed over `tokens_known`; cost summed over rows not unknown (`cost_known` false or `reserved`), unknown counted separately | :207-235 |
| User scope | `ai.usage` has no user column: a user sees rows whose `run_id` is an own task or `execution_id` an own execution | :64-78 |
| **estimated_avoided_ai_calls** | `COUNT(*)` of `plugins.executions` joined to their version where `status = 'succeeded'`, no `ai.usage` row carries the execution id, and the version declares `replaces_ai_purpose IS NOT NULL`, within the scope (owner, `started_at` window, plugin, workflow). One avoided call per such execution. An **estimate**: it assumes each execution replaced exactly one call of that purpose | :238-256 |

The API labels it `estimated_avoided_ai_calls {value, method}` with the method text
(observatory.py:513-519). In this branch two built-ins declare `replaces_ai_purpose =
unstructured_interpretation`: `text.extract.fields` (`app/plugins/library/text.py:510-523`) and
`data.csv.parse` (`app/plugins/library/ingestion.py:722-735`).
