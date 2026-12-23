# Zero-token execution report (Phase 2)

**Environment: local throwaway database only.** Nothing here ran in production. Evidence file:
[`evidence/phase2-demo-run.json`](evidence/phase2-demo-run.json), produced by
`scripts/ops/phase2-demo-report.py` on branch `feat/phase2-plugin-registry` (commit 3751f65,
alembic head 0043) against a freshly migrated throwaway Postgres 17. The same assertions run in
CI-style tests: `tests/test_plugins_demos_db.py` (5 tests) and `tests/test_plugins_demos_unit.py`
(13 tests).

## How "zero tokens" is proven

1. **Guard.** Every demo run executes inside `forbid_model_calls()` (`app/ai/attribution.py`). It
   patches every model entry point: `ClaudeGateway.call`, `HttpTextProvider.stream` (Gemini,
   OpenAI), the Anthropic SDK `Messages`/`AsyncMessages` `.create`/`.stream`, and `ClaudeCLI.run`.
   Each attempt is counted *even if a caller swallows the error*. Count: **0**.
2. **Durable record.** Every model call writes an `ai.usage` row (reservation before the call), and
   the row carries the bound `execution_id` / `run_id` / `correlation_id`. Rows for the demo runs:
   **0** (`ai_usage_for(run_id=…)`).
3. **Analytics.** `GET /api/v1/observatory/analytics` (`app/plugins/metrics.py:summary`) works out
   python-only vs AI-assisted from `ai.usage` with an EXISTS per execution, so it does not rely on
   the executor's own flag.
4. **No hidden fallback.** Plugin discovery is SQL plus deterministic rules
   (`app/plugins/discovery.py`), with no LLM and no embeddings. Built-in plugins import no `app.ai`
   module. An AST test in `tests/test_plugins_library_unit.py` forbids `app.ai`, HTTP clients,
   sockets, subprocess, pickle, yaml, importlib, `eval`/`exec`/`open` in handler modules.

## Results (from the evidence file)

| Workflow | Version | Status | Steps | Executions | Python-only | AI calls | Tokens | Artifacts | Run wall ms | Domain result |
|---|---|---|---|---|---|---|---|---|---|---|
| A `demo.products_compare` | 1 | succeeded | 10 | 10 | yes | 0 | 0 | 0 | 1562 | 5 products kept; cheapest B200, €3.94 |
| B `demo.flights_compare` (JSON) | 1 | succeeded | 8 | 8 | yes | 0 | 0 | 1 | 1347 | best DL2, score 0.941463, $399 |
| B′ `demo.flights_compare_xlsx` | 1 | succeeded | 8 | 8 | yes | 0 | 0 | 1 | 1401 | best DL2 (identical to JSON) |
| C `demo.candles_daily` | 1 | succeeded | 7 | 7 | yes | 0 | 0 | 0 | 1201 | 72 hourly candles valid → 3 daily OHLC bars |

C's daily bars, and A's B200 price (4.25 USD ÷ 1.08 = €3.94), were also recomputed by hand from the
fixture files with plain Python. They match the output exactly.

## Counters (canonical analytics)

| Counter | Value |
|---|---|
| Total executions | 33 |
| Python-only executions | 33 |
| AI-assisted executions | 0 |
| AI dependency ratio | 0.0 |
| AI calls (all purposes) | 0; breakdown by purpose is empty |
| Known input/output tokens | 0 / 0 |
| Calls with unknown tokens | 0 |
| Actual AI cost (known) | $0; unknown-cost calls: 0 |
| Model-call guard attempts | 0 |
| **Estimated avoided AI calls** | **2, an ESTIMATE**, see below |

**Definition of the estimate** (`metrics.avoided_estimate`): succeeded executions with no `ai.usage`
row whose plugin version declares `replaces_ai_purpose`. Only `data.csv.parse` and
`text.extract.fields` declare one (`unstructured_interpretation`). Here, the two `data.csv.parse`
executions in A and C count. It is an upper-bound heuristic ("without this plugin, a model might
have been asked to read the CSV"), not a measured saving. It is always served with `label:
"estimate"`.

## Reuse across workflows without an LLM

19 distinct plugin versions were used. **9 are used by at least 2 different workflows**, all with
the exact same pinned version `1.0.0`:

| Plugin | Workflows |
|---|---|
| `analysis.stats.summary` | candles, flights, flights_xlsx |
| `data.datetime.normalize` | candles, flights, flights_xlsx |
| `data.table.dedupe` | flights, flights_xlsx, products |
| `data.table.filter` | flights, flights_xlsx, products |
| `data.units.normalize` | flights, flights_xlsx, products |
| `analysis.score.weighted` | flights, flights_xlsx |
| `data.csv.parse` | candles, products |
| `report.artifact.draft` | flights, flights_xlsx |
| `report.json.result` | candles, products |

Counting only the three distinct domains (A, B JSON, C), 7 plugins are shared.
`tests/test_plugins_demos_db.py` also shows that:
- re-running A with the same Idempotency-Key returns the same run (`created=false`) and adds no
  executions;
- a second run with a new key reuses the same pinned versions: `distinct_runs` goes from 1 to 2 per
  plugin, and the result's sha256 is identical across runs.

## What this does not show

- Production behaviour. Nothing was deployed, and migrations 0041–0043 are not applied anywhere
  except throwaway databases.
- Cost savings in money. The estimate counts calls, not dollars.
- AI-assisted paths. Phase 2 has no workflow step that calls a model. Attribution of real model
  calls is covered by `tests/test_ai_attribution_{unit,db}.py`, which use fake transports, not real
  providers.
