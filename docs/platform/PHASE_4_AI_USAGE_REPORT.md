# Phase 4: AI usage report

**Real provider calls made by Phase 4: 0.** Every AI number below comes from a CONTROLLED MOCK
(`tests/fake_claude.py` FakeClaude behind the real `ClaudeGateway` and the real `BuilderAi`).
The builder was not deployed; production made no builder call.

## 1. Provider and credential state (checked 2026-12-24, booleans only, no values read)

| Item | State |
|---|---|
| Anthropic key | set, **rejected** by the provider (`ai_models_unavailable` / `ai_auth_failed`, latest 06:08Z, 4 in 24 h) |
| Gemini / OpenAI keys | set; not verified; the builder does not use them |
| `AI_MODEL_MAIN` / `AI_MODEL_ROUTER` | `claude-opus-5-5` / `claude-haiku-5-5` (production settings) |
| `AI_MODEL_PRICES` | empty in production (a builder call would be refused `model_not_priced` until priced) |
| Builder settings defaults | `BUILDER_ENABLED=false`, `BUILDER_AI_ENABLED=false`, `BUILDER_AI_BUDGET_USD=0`, 3 attempts, 8000 output tokens, 20 calls/user/day |

The builder uses only the existing Claude gateway. Providers were **not** switched silently, no
credential was configured, and existing budgets are unchanged (`builder` is a new, separate budget
whose cap defaults to 0, which refuses every call).

## 2. What is recorded per call

`builder.ai_calls` (one row per attempt and per refusal) next to the gateway's `ai.usage` row:

provider, model requested, model actual, purpose (`workflow_generation`,
`capability_generation`), the requirement id, the workflow/plugin proposal id, the reason (why AI
was needed), attempt, retry count (**unknown**: the SDK does not report transport retries),
result (`ok`, `invalid_output`, `refused`, `blocked`, `error`), error code, duration, input and
output tokens, cost (or unknown, `cost_known=false`), the `ai.usage` id and the correlation id.
`ai.usage` stays the spend of record; `usage_for_requirement` reconciles both and reports
`unlinked_usage_calls` when they differ.

A needed call that was not made (AI off, disabled, paused, not configured, budget, daily limit) is
recorded as `result=blocked` with no tokens and no `ai.usage` row.

## 3. Creation cost vs execution cost

`GET /api/v1/builder/usage` separates the one-time **creation** cost (the user's builder model
calls) from the recurring **execution** cost (`ai_usage_for(run_id=…)` over the user's runs of
workflows the builder published or reused). Builder workflows are `python_only` with
`max_ai_calls: 0`, so execution cost is 0 by construction and measured, not assumed.

## 4. Measured (mock) evidence from the HTTP demo suite

`tests/test_builder_api_db.py` (real app, real Postgres 17, real worker):

| Scenario | Model calls | Tokens in / out | ai.usage rows | Notes |
|---|---|---|---|---|
| Demo A: product comparison reuse | 0 | 0 / 0 | 0 | under `forbid_model_calls`; reuse of `demo.products_*`, run succeeded |
| Demo B: compose, approve, publish, 2 runs with different data | 0 | 0 / 0 | 0 | ranks equal values computed in the test |
| AI-designed workflow: design | 2 (attempt 1 used an invented plugin, refused by the compiler and fed back) | 1850 / 820 (mock) | 2 | both rows linked to the proposal and to `ai.usage` |
| … then approved, published and run 3 times | 0 | 0 / 0 | +0 | under `forbid_model_calls` |
| … same requirement again | 0 | — | +0 | resolves `via=mapping`; `mode=ai` refused `ai_not_needed` |
| Demo C: plugin generation | 1 | 1200 / 2400 (mock) | 1 | static validation passed; executable tests blocked |
| Demo D: AI disabled (supported + unsupported) | 0 | — | 0 | refusals recorded as `blocked` rows |
| Demo E / G / F | 0 | — | 0 | |

## 5. Token control

| Control | Where |
|---|---|
| AI only when needed | resolver `AiDecision`; service refuses `mode=ai` with `ai_not_needed` |
| Explicit off | `ai_mode=off` (default) and `BUILDER_AI_ENABLED=false`: checked before any prompt is built |
| Reuse first | requirement mappings, pattern reuse, deterministic composition, identical-design reuse (`context_sha256`), identical-spec reuse (`spec_sha256`) |
| Minimal context | design prompt: needs, AI reasons and ≤ 12 + matched plugin cards (ref, name, one line, field names and types); generation prompt: the spec's contract fields only |
| Bounded attempts | `BUILDER_AI_MAX_ATTEMPTS` (3), `BUILDER_AI_MAX_OUTPUT_TOKENS` (8000) |
| Budget | `builder` budget cap `BUILDER_AI_BUDGET_USD` (default 0) within the shared monthly cap (`app/ai/budget.py`) |
| Daily limit | `BUILDER_AI_CALLS_PER_DAY` per user (Asia/Kolkata day), reserved atomically before each call in `builder.ai_reservations` (Phase 5, migration 0056; docs/platform/PHASE_5_ATOMIC_AI_BUDGET.md) |
| Idempotency | every write carries an Idempotency-Key; a replay never calls a model again |
| Zero-token reruns | published builder workflows are `python_only`, `max_ai_calls: 0`; workflow definitions are reused, never stale business data (inputs are given per run) |

## 6. Recommendation

Real AI provider activation: **no-go** until the owner provides a working Anthropic credential
(the current one is rejected), prices the builder model in `AI_MODEL_PRICES`, sets
`BUILDER_AI_BUDGET_USD` > 0 and enables `BUILDER_AI_ENABLED`, and a real-provider smoke test
(one design call, one generation call) is recorded. Nothing in Phase 4 requires AI to be on:
reuse, composition, validation and the AI-off gap report work without it.
