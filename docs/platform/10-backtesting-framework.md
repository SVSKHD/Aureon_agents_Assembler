# 10 — Aureon Backtesting Framework specification

**Research only. No live trading, no order execution, no broker write APIs** — enforced by AST import bans extended to
all research modules and research plugins (today only `app/aureon/*` and Dhan are covered: `tests/test_aureon_unit.py:332`,
`tests/test_dhan_read_only.py`; **no equivalent for `app/agents/research/`** — VERIFIED gap, closed in Phase 7).
Extends the existing engine; no second backtester.

## 1. Baseline (VERIFIED)
| Area | Today |
|---|---|
| Engine | `app/agents/research/backtest.py`: decision at close i, fill at open i+1; half-spread + slippage bps, fees bps, Decimal; open position closed at last close and flagged; strategy called once on whole frame (causality relies on causal indicators, tested `tests/test_research_unit.py:156,177`) |
| Metrics | trades, wins, losses, win_rate, net_pnl, gross profit/loss, expectancy, profit_factor, max_drawdown, fees, costs (`backtest.py:132-172`). No Sharpe/Sortino/equity curve/exposure |
| Strategies | `REGISTRY={ema_cross, ema_pullback}` (`strategies.py:82`), immutable `strategy_versions` |
| Grid | `grid_params` + POST `/api/trading/strategies/backtest` queues one run per combo (`services/research.py:754`, `api/v1/trading.py:993`) — **no holdout ⇒ overfitting risk** |
| Jobs | `trading.backtest_runs` queued→running via SKIP LOCKED, **no lease/recovery** (fixed on Phase 1 branch, migration 0040) |
| Data | `load_candles` reads `trading.market_candles` (842,225 rows, 245 instruments, 2016-12 → 2026-12-14); `mt5.bars` 6,342 rows of which **6,212 have 1970 timestamps** (ingest bug); `aureon.bars`, `mt5.candles` empty |
| Indicators | ema (SMA seed), sma, rsi, adx, atr (Wilder, SMA seed), macd, bb, vwap, `structure` pivots |
| Import | no market-data CSV/Excel import (openpyxl only in `services/chat_attachments.py:186`) |
| Deps | numpy, pandas, openpyxl; **no scipy/pyarrow** |
| AI | `agents/research/ai.py` explanation via gateway; model recorded fixed on Phase 1 branch |

## 2. Datasets (PROPOSED, Phase 7)
* Upload CSV/XLSX → `research.datasets` + `research.dataset_versions` (sha256 of normalised Parquet, row count,
  symbol, timeframe, tz, source, column map, quality report). Files under `DATA_ROOT/datasets/<id>/<version>.parquet`
  (adds `pyarrow`).
* Ingestion plugin (`data.dataset.ingest_*`, det): column auto-map with user confirmation, timezone normalisation to UTC,
  open-time convention (same as `market_candles`), duplicate/gap/zero-range/bad-tick detection (reuse
  `mt5_dataset.py` BADTICK cleaning logic), epoch-unit sanity check (prevents the `mt5.bars` 1970 bug).
* Datasets are immutable; edits create new versions. Every backtest records `dataset_version_id` (or candles query hash).
* Splits stored as data: `research.dataset_splits(dataset_version_id, kind train|validation|holdout, start, end, sealed)`.
  **Holdout is sealed**: the API refuses metrics on holdout until a candidate is frozen; each holdout evaluation is
  logged and counted (no repeated peeking).

## 3. Deterministic research (Python, before any AI)
Detectors as `ta.detect.*` det plugins, each returns per-bar features + events with bar index (causal: uses ≤ i):
candlestick patterns (engulfing, pin bar, inside/outside, doji, morning/evening star); chart patterns (double top/bottom,
triangles, flags — pivot based on `structure`); price action & market structure (HH/HL/LH/LL, **BOS**, **CHoCH**);
liquidity proxies (equal highs/lows, sweeps, session high/low runs, wick rejection); support/resistance (pivot clusters,
round numbers, prior day/week levels, touches); momentum/volatility (RSI, ADX, ATR percentile, BB width); chop & fakeout
(choppiness index, ADX<threshold, breakout failure within N bars); regime (trend/range/high-vol via ADX+ATR percentile,
optional HMM later). Sessions from `app/agents/trading/types.py:54-87`.

**Opportunity discovery**: label historical bars with forward outcome (MFE/MAE over horizon, R-multiples with ATR stop)
→ entry/exit opportunity tables; aggregate monthly & yearly (count, hit rate, avg R, by regime/session).

## 4. Validation
* Walk-forward: rolling/anchored windows; optimise on train, evaluate on next window; report per-window and stitched OOS.
* Metrics added: equity curve, Sharpe/Sortino (daily), exposure, avg R, MAE/MFE, trade distribution by regime/session.
* Cost model unchanged (existing Decimal costs); sensitivity sweep on spread/slippage.
* Overfitting guards: number of trials recorded, deflated-Sharpe-style penalty (INFERRED need), minimum trades.

## 5. AI review (Claude Sonnet, after Python)
Input: completed deterministic report (features, trades sample with context windows, metrics) — never raw data feeds.
Output (structured, validated): per setup `class ∈ {valid_setup_valid_timing, valid_setup_wrong_timing, invalid_setup}`,
rationale, proposed rule changes as **machine-readable parameter/rule deltas**. Step `purpose="setup_review"`,
`necessity=required` initially (see 06). Model: config prices `claude-sonnet-5-5` (`app/core/config.py:61`, VERIFIED);
newer Sonnet IDs exist — **owner decision**.
**Python then validates** each proposed improvement on walk-forward OOS and only then on the sealed holdout; accepted
only if it improves OOS without degrading holdout beyond threshold. AI never sees holdout results before freeze.

## 6. Replay & charts
Historical replay API streams bars + detector events + trades bar-by-bar (`GET /api/v1/research/replay/{run}`, cursor).
FE: candlestick chart with overlays (levels, BOS/CHoCH markers, trades, regime shading) — needs a chart lib (none
present, see 09; recommend `lightweight-charts`, Apache-2.0).

## 7. Integration
Backtests become workflow steps (`research.backtest.run`) on the orch engine; research worker keeps executing heavy runs
(`execution=worker`). Results are artifacts; review approvals use the canonical approval engine.
