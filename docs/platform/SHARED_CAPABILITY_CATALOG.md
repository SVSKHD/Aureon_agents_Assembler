# Shared capability catalogue (Phase 2)

Generated from the code: `app.plugins.library.builtin_plugins()` and
`app.plugins.adapters.future.future_contracts()`. Nothing here is hand-written. Regenerate with
`python scripts/ops/plugin-catalogue.py > docs/platform/SHARED_CAPABILITY_CATALOG.md`;
`tests/test_plugins_catalogue_doc.py` fails when this file is stale.

**Built-ins: 57** (all `creation_method=builtin`, `trust=builtin`). **Future contracts: 5** (registered as `draft`, no handler: they cannot execute in Phase 2). Mode `worker` = wraps an existing orch action; not executable by the Phase 2 in-process adapter.

## analysis (15)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `analysis.compare.numeric` | 1.0.0 | analysis.compare.numeric | deterministic | none | inproc | 60 | — | 6 |
| `analysis.outliers` | 1.0.0 | analysis.outliers | deterministic | none | inproc | 60 | — | 6 |
| `analysis.percent` | 1.0.0 | analysis.percent | deterministic | none | inproc | 60 | — | 6 |
| `analysis.rank` | 1.0.0 | analysis.rank | deterministic | none | inproc | 60 | — | 6 |
| `analysis.score.weighted` | 1.0.0 | analysis.rank, analysis.score.weighted | deterministic | none | inproc | 60 | — | 6 |
| `analysis.stats.summary` | 1.0.0 | analysis.stats.summary | deterministic | none | inproc | 60 | — | 6 |
| `analysis.threshold` | 1.0.0 | analysis.threshold | deterministic | none | inproc | 60 | — | 6 |
| `analysis.timeseries.resample` | 1.0.0 | analysis.ohlc.resample, analysis.timeseries.resample | deterministic | none | inproc | 60 | — | 6 |
| `places.candidates.filter` | 1.0.0 | trip.candidates.filter | deterministic | none | inproc | 10 | — | 6 |
| `places.dedupe` | 1.0.0 | geo.dedupe | deterministic | none | inproc | 10 | — | 6 |
| `places.geo.legs` | 1.0.0 | geo.distance | deterministic | none | inproc | 10 | — | 6 |
| `places.hours.check` | 1.0.0 | geo.hours.check | deterministic | none | inproc | 10 | — | 6 |
| `places.route.order` | 1.0.0 | geo.route.order | deterministic | none | inproc | 10 | — | 6 |
| `places.schedule.suggest` | 1.0.0 | trip.schedule.suggest | deterministic | none | inproc | 10 | — | 6 |
| `places.trip.conflicts` | 1.0.0 | trip.conflicts | deterministic | none | inproc | 10 | — | 6 |

## ingestion (9)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `data.csv.parse` | 1.0.0 | table.parse.csv | deterministic | none | inproc | 120 | — | 7 |
| `data.datetime.normalize` | 1.0.0 | table.normalize.datetime | deterministic | none | inproc | 60 | — | 7 |
| `data.excel.parse` | 1.0.0 | table.parse.excel | deterministic | none | inproc | 120 | — | 7 |
| `data.json.parse` | 1.0.0 | table.parse.json | deterministic | none | inproc | 120 | — | 7 |
| `data.table.detect_types` | 1.0.0 | table.detect.dtypes | deterministic | none | inproc | 60 | — | 6 |
| `data.table.inspect` | 1.0.0 | table.inspect.schema | deterministic | none | inproc | 60 | — | 6 |
| `data.table.validate` | 1.0.0 | table.validate | deterministic | none | inproc | 60 | — | 6 |
| `data.table.validate` | 1.1.0 | table.validate | deterministic | none | inproc | 60 | — | 4 |
| `document.spreadsheet.text` | 1.0.0 | document.extract.text | deterministic | none | inproc | 120 | `app.services.chat_attachments:spreadsheet_text` | 6 |

## integration (4)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `orch.freefall.capabilities` | 1.0.0 | agent.action, agent.freefall | nondeterministic | none | worker | 120 | `app.orchestrator.actions:ACTIONS['freefall.capabilities']` | 1 |
| `orch.freefall.task.cancel` | 1.0.0 | agent.action, agent.freefall | nondeterministic | none | worker | 120 | `app.orchestrator.actions:ACTIONS['freefall.task.cancel']` | 1 |
| `orch.freefall.task.cancel` | 1.1.0 | agent.action, agent.freefall | nondeterministic | stop | worker | 120 | `app.orchestrator.actions:ACTIONS['freefall.task.cancel']` | 1 |
| `orch.freefall.task.submit` | 1.0.0 | agent.action, agent.freefall | nondeterministic | external_write | worker | 120 | `app.orchestrator.actions:ACTIONS['freefall.task.submit']` | 1 |

## reporting (6)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `report.artifact.draft` | 1.0.0 | report.artifact.draft | deterministic | artifact | inproc | 10 | — | 6 |
| `report.chart.data` | 1.0.0 | report.chart.data | deterministic | none | inproc | 60 | — | 6 |
| `report.csv.export` | 1.0.0 | report.export.csv | deterministic | none | inproc | 60 | — | 6 |
| `report.excel.export` | 1.0.0 | report.export.excel | deterministic | none | inproc | 60 | — | 6 |
| `report.json.result` | 1.0.0 | report.json | deterministic | none | inproc | 60 | — | 6 |
| `report.table.summary` | 1.0.0 | report.table.summary | deterministic | none | inproc | 60 | — | 6 |

## research (4)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `research.indicators.compute` | 1.0.0 | research.indicator, research.indicator.adx, research.indicator.atr, research.indicator.bollinger, research.indicator.ema, research.indicator.macd, research.indicator.rsi, research.indicator.sma, research.indicator.vwap | deterministic | none | inproc | 60 | `app.agents.research.indicators:compute_spec` | 6 |
| `research.ohlc.validate` | 1.0.0 | research.ohlc.validate, table.validate | deterministic | none | inproc | 60 | — | 6 |
| `research.strategy.signals` | 1.0.0 | research.strategy.signals | deterministic | none | inproc | 60 | `app.agents.research.strategies:REGISTRY` | 6 |
| `research.structure.detect` | 1.0.0 | research.structure | deterministic | none | inproc | 60 | `app.agents.research.indicators:structure` | 6 |

## text (9)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `places.maps_url.parse` | 1.0.0 | geo.parse.maps_url | deterministic | none | inproc | 10 | — | 6 |
| `text.duplicates` | 1.0.0 | text.detect.duplicates | deterministic | none | inproc | 60 | — | 6 |
| `text.extract.fields` | 1.0.0 | text.extract.fields | deterministic | none | inproc | 60 | — | 6 |
| `text.extract.fields` | 1.1.0 | text.extract.fields | deterministic | none | inproc | 60 | — | 4 |
| `text.extract.urls` | 1.0.0 | text.extract.urls | deterministic | none | inproc | 60 | — | 6 |
| `text.keywords.match` | 1.0.0 | text.match.keywords | deterministic | none | inproc | 60 | — | 6 |
| `text.normalize` | 1.0.0 | text.normalize | deterministic | none | inproc | 60 | — | 6 |
| `text.regex.match` | 1.0.0 | text.match.regex | deterministic | none | inproc | 60 | — | 7 |
| `text.regex.match` | 1.1.0 | text.match.regex | deterministic | none | inproc | 60 | — | 4 |

## transformation (10)

| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |
|---|---|---|---|---|---|---|---|---|
| `data.table.aggregate` | 1.0.0 | table.aggregate | deterministic | none | inproc | 60 | — | 6 |
| `data.table.dedupe` | 1.0.0 | table.dedupe | deterministic | none | inproc | 60 | — | 6 |
| `data.table.filter` | 1.0.0 | table.filter | deterministic | none | inproc | 60 | — | 6 |
| `data.table.filter` | 1.1.0 | table.filter | deterministic | none | inproc | 60 | — | 4 |
| `data.table.join` | 1.0.0 | table.join | deterministic | none | inproc | 60 | — | 6 |
| `data.table.map_columns` | 1.0.0 | table.map.columns | deterministic | none | inproc | 60 | — | 6 |
| `data.table.missing` | 1.0.0 | table.detect.missing | deterministic | none | inproc | 60 | — | 6 |
| `data.table.sort` | 1.0.0 | table.sort | deterministic | none | inproc | 60 | — | 6 |
| `data.table.transform` | 1.0.0 | table.transform.columns | deterministic | none | inproc | 60 | — | 6 |
| `data.units.normalize` | 1.0.0 | table.normalize.currency, table.normalize.duration, table.normalize.units | deterministic | none | inproc | 60 | — | 6 |

## Future contracts (describe-only)

| Plugin | Category | Capabilities | Side effect | Network | Approval | Mode |
|---|---|---|---|---|---|---|
| `net.fetch@1.0.0` | ingestion | net.fetch | none | allowlist | False | worker |
| `net.browser.render@1.0.0` | ingestion | net.browser.render | none | allowlist | False | worker |
| `html.extract@1.0.0` | text | html.extract | none | none | False | worker |
| `gmail.search@1.0.0` | integration | mail.search | none | allowlist | False | worker |
| `gmail.draft@1.0.0` | integration | mail.draft | external_write | allowlist | True | worker |
