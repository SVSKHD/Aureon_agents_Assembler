# Phase 4: Capability resolver (Workstream A)

`app/builder/resolver.py` and `app/builder/vocabulary.py`. Deterministic, read-only, and
model-free: the module imports nothing under `app.ai` or any provider (asserted by an AST test),
and every DB test resolves under `forbid_model_calls()` with zero model attempts and zero
`ai.usage` rows.

**This is a vocabulary, not language understanding.** The resolver does not claim arbitrary
natural-language understanding. Phrasing outside the listed terms reaches no capability and is
reported back as `unmatched_terms`; the AI decision then says `no_known_pattern`, and only an
explicit user choice (`ai_mode=allowed`) plus every AI gate can turn that into a model call.

## Inputs and output

`resolve(db, *, text, params, ai_mode, user_id, ai_block, settings) -> Resolution`

| Resolution field | Meaning |
|---|---|
| `requirement_key` | sha256 of `{key_version, normalised text with values replaced by typed placeholders, param names and JSON types}` |
| `outcome` | `reuse_workflow`, `needs_parameters`, `compose`, `ambiguous`, `needs_ai_design`, `capability_gap` |
| `workflows` | matches: `via` mapping (1.0) / pattern / catalogue (≤ 0.5, never decides), `missing_inputs`, proposed `run_inputs`, pins, `python_only` |
| `needs` | capability tags found, each with plugin matches from `app/plugins/discovery.py` (active and deprecated versions; execution mode, AI usage, permissions from the version rows) |
| `gaps` | missing capabilities, with `generation_allowed` and a `refusal` for policy gaps |
| `params`, `missing_params` | structured params win; text values carry their source and span |
| `ambiguities` | two patterns tie, or the text gives conflicting values for one parameter |
| `ai` | `AiDecision{needed, reasons, allowed, blocked_by, explanation}` |
| `explanation`, `unmatched_terms` | which vocabulary entries matched, which words did not |

## Order of resolution

1. **Requirement mappings** (`builder.requirement_mappings`, written when a builder workflow is
   published): a hit scores 1.0 and wins over every pattern. This is how an AI-designed workflow
   is reused afterwards at zero tokens (tested over HTTP: the second identical requirement
   resolves `via=mapping` and `mode=ai` is refused with `ai_not_needed`). A mapping counts only
   for the owner of the proposal it was published from (security review F6): another user's
   approved requirement is never their default answer, and a mapping whose proposal is gone
   counts for nobody.
2. **Known patterns** (4): product comparison, flight comparison, trading research, daily
   candles, each pointing to existing demo workflows. A workflow is proposed only if its pinned
   plugins cover every need in the text, so Demo B (Excel and a chart) composes instead of wrongly
   reusing `demo.products_parallel`.
3. **Catalogue suggestions**: workflows whose title/description share words; score ≤ 0.5.
4. **Needs**: 278 phrases → 66 capability tags (every tag exists in the installed catalogue,
   asserted by test), ranked with `discovery.rank`.
5. **Gaps**: a need with no plugin, or a known-gap phrase (8 known gaps, 81 trigger phrases).
   If a draft plugin already declares the capability, `generation_allowed=false` with a refusal
   naming the draft: duplicate generation is prevented. A known gap now covered by an active
   plugin becomes an ordinary need.
6. **Parameters**: quoted values, `k=v`, file names, top N, percent, max duration, max price or
   upper bound, intervals, target/source currency and flags, each with its span in the text.
   Run inputs are filled from v2 declared inputs (or step-keyed overrides for v1 demos).
7. **Ambiguity**.
8. **Outcome and AI decision**: gap → ambiguous → reuse / needs-parameters → compose / novel
   composition → no known pattern.

## When AI is (not) needed

| Situation | `ai.needed` | Reason |
|---|---|---|
| A mapping or pattern workflow covers the needs and all inputs are known | false | reuse |
| Same, inputs missing | false | `needs_parameters`: the user supplies them; AI cannot invent data |
| Every need is available and a recipe exists | false | deterministic composition |
| Needs span two specialised domains | true | `novel_composition` |
| Nothing in the vocabulary matched | true | `no_known_pattern` |
| A generatable gap | true | `missing_capability` |
| Only policy-refused gaps (trade execution, live broker, Phase 7 backtesting) | false | nothing may be generated |

"Do not invoke AI when a suitable approved workflow already exists and all required parameters
are available": enforced twice, by the resolver's decision and by the service, which refuses
`mode=ai` with 409 `ai_not_needed` whenever `ai.needed` is false.

## Known gaps

| Gap | Capability | Generation |
|---|---|---|
| `text_sentiment` | text.classify.sentiment | allowed |
| `text_translate` | text.translate | allowed |
| `document_pdf_text` | document.extract.pdf | allowed |
| `image_ocr` | image.extract.text | allowed |
| `research_setup_evaluate` | research.setup.evaluate (entry/exit evaluation) | allowed |
| `trade_execution` | trade.order.execute | **refused**: no trade execution |
| `broker_connection` | broker.connect | **refused**: no live broker connections |
| `research_backtest` | research.backtest | **refused**: full backtesting is Phase 7 |

## Requirement key and variations (Demo G)

Values in the text become typed placeholders (`_str_`, `k=_val_`, `_file_<ext>_`, `_cur_`,
`_interval_`, `_num_`); structured params add only name and JSON type. Capability words and flags
stay in the key. The five Demo G variations (file names, currencies, top-N) share one key and one
workflow (tested in `tests/test_builder_resolver_db.py` and over HTTP in
`tests/test_builder_api_db.py::test_demo_g_variations_reuse_the_same_capability`).

## Limits

- Vocabulary only; unknown phrasing is reported, not guessed.
- Demo A reaches `reuse_workflow` only with the content supplied as a structured parameter
  (`products_csv` or an alias); a file name in the text is not its content.
- "to/into <code>" counts as a currency conversion; "in USD" alone does not.

## Tests

`tests/test_builder_resolver_unit.py` (30), `tests/test_builder_resolver_db.py` (12), plus the HTTP
demos in `tests/test_builder_api_db.py`. Results are in PHASE_4_TEST_REPORT.md.
