# 06 — AI dependency reduction specification (PROPOSED)

Objective: the platform accumulates deterministic capabilities and measurably reduces unnecessary AI calls.

## 1. Policy
1. Registered deterministic workflows execute with zero LLM calls (test-enforced, 04 §7).
2. The builder must search the registry first; AI composition is used only when no approved workflow matches the intent
   (match = same capability tags + compatible input schema).
3. AI codegen only for a missing capability (`CapabilityRequest`), never to re-implement an existing plugin.
4. Each `ai` step declares `purpose` and `necessity`: `required` (judgement, free text), `optional` (enrichment),
   `replaceable` (a det implementation is plausible).

## 2. Operation signatures
For every AI call: `signature = sha256(purpose, plugin_id, input schema shape, output schema shape)` (not the content).
`obs.ai_operation_signatures` aggregates calls, cost, output-variance metrics:
* **Output determinism**: for classification outputs, agreement rate across calls with equal `prompt_hash`.
* **Rule-ability**: share of outputs explained by a simple det baseline run in shadow (see §3).

## 3. Replacement pipeline
1. Candidate = signature with ≥ N calls/month and structured output (enum/JSON).
2. A det plugin (hand-written or AI-generated via the sandbox pipeline) is run **in shadow** on the same inputs; results
   are compared, not used.
3. If agreement ≥ threshold over a holdout window, propose replacement: a workflow version bump with
   `replaces_ai_signature`, requiring human approval. AI step may stay as `optional` fallback.
4. Report: monthly AI cost avoided, calls avoided, accuracy delta.

## 4. Caching
Same `prompt_hash` + same model + `temperature=0` + purpose marked cacheable ⇒ reuse stored output (`replayed_from` in
`ai.usage`). Prompt caching in the gateway already exists (VERIFIED `app/ai/gateway.py`).

## 5. Metrics (Observatory)
AI cost per run, AI share of steps, optional-AI skip rate, replacement candidates, avoided cost, plugin reuse count,
new capabilities generated vs reused.

## 6. Example (research, 10)
Setup classification by Sonnet (valid/valid-timing, valid/bad-timing, invalid) is `required` initially; detectors
(BOS/CHoCH, regime, fakeout) produce features; once a det classifier agrees ≥ threshold on unseen data, the Sonnet
step becomes `optional`.
