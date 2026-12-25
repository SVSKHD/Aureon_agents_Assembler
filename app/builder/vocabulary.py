"""The requirement vocabulary of the deterministic resolver (Workstream A, Phase 4).

Pure data, no I/O and no model. This is a VOCABULARY, not natural-language understanding:
the resolver recognises exactly the phrases listed here (after `resolver.normalize`) and says
which ones matched. Anything else is reported as an unmatched word.

Four tables:

1. `LEXICON`: phrase -> capability tags. Every tag is a REAL capability tag declared by a plugin
   of the installed catalogue (app/plugins/library, app/plugins/adapters), or a dot-prefix of
   one (`research.indicator` matches `research.indicator.rsi`). The unit tests check this
   against the catalogue, so a renamed tag fails loudly instead of silently missing.
2. `KNOWN_PATTERNS`: requirement patterns -> existing workflow ids (Phase 2/3 demos), the run
   inputs those workflows need and which parameter names fill them.
3. `KNOWN_GAPS`: capabilities that are recognisable but that NO plugin provides, each a
   `CapabilityGap` template. Some are refused by policy (`generation_allowed=False`).
4. Word lists that are recognised but carry no capability (`FILLER_WORDS`, `DOMAIN_WORDS`,
   `STOPWORDS`): they are never reported as unmatched.

Phrases are written in their normalised form: lower case, words separated by one space,
hyphens and slashes read as spaces ("non-stop" is "non stop", "entry/exit" is "entry exit").
Matching is longest phrase first, and a word belongs to at most one phrase.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from app.builder.contracts import CapabilityGap

VOCABULARY_VERSION = "1"

# --------------------------------------------------------------------------- 1. lexicon


@dataclass(frozen=True, slots=True)
class Term:
    phrase: str  # normalised phrase (words separated by single spaces)
    tags: tuple[str, ...]  # capability tags (exact, or a dot-prefix of real tags)


def _terms(tags: tuple[str, ...], *phrases: str) -> tuple[Term, ...]:
    return tuple(Term(p, tags) for p in phrases)


LEXICON: tuple[Term, ...] = (
    # ingestion
    *_terms(("table.parse.csv",), "csv", "csv file", "comma separated", "tsv"),
    *_terms(
        ("table.parse.excel",), "excel", "xlsx", "xls", "spreadsheet", "spreadsheets", "workbook"
    ),
    *_terms(("table.parse.json",), "json", "json file", "json records"),
    *_terms(("document.extract.text",), "spreadsheet text", "spreadsheet to text"),
    *_terms(("table.inspect.schema",), "inspect", "inspect schema", "schema", "list columns"),
    *_terms(("table.detect.dtypes",), "detect types", "column types", "data types", "cast types"),
    *_terms(("table.map.columns",), "select columns", "rename columns", "map columns"),
    *_terms(
        ("table.normalize.datetime",),
        "timestamps",
        "timestamp",
        "timezone",
        "timezones",
        "time zone",
        "time zones",
        "utc",
        "normalise dates",
        "normalize dates",
    ),
    *_terms(("table.validate",), "validate", "validation", "invalid", "invalid rows"),
    # transformation
    *_terms(
        ("table.filter",),
        "filter",
        "filters",
        "filtered",
        "filtering",
        "exclude",
        "drop rows",
        "remove rows",
    ),
    *_terms(("table.sort",), "sort", "sorted", "sorting", "order by"),
    *_terms(
        ("table.aggregate",),
        "aggregate",
        "aggregation",
        "group",
        "grouped",
        "group by",
        "per category",
        "per group",
        "totals",
        "total",
    ),
    *_terms(
        ("table.dedupe",),
        "dedupe",
        "deduplicate",
        "de duplicate",
        "duplicates",
        "duplicate rows",
        "remove duplicates",
    ),
    *_terms(("text.detect.duplicates",), "duplicate text", "near duplicates", "similar text"),
    *_terms(("table.detect.missing",), "missing values", "missing data", "nulls", "blanks"),
    *_terms(
        ("table.transform.columns",),
        "derive column",
        "derived column",
        "computed column",
        "transform columns",
    ),
    *_terms(("table.join",), "join", "joined", "merge", "merged", "combine tables", "lookup"),
    *_terms(
        ("table.normalize.units",),
        "units",
        "normalise units",
        "normalize units",
        "convert units",
        "unit conversion",
    ),
    *_terms(
        ("table.normalize.currency",),
        "currency",
        "currencies",
        "exchange rate",
        "exchange rates",
        "convert currency",
        "convert prices",
        "normalise prices",
        "normalize prices",
        "convert currencies",
    ),
    *_terms(
        ("table.normalize.duration",),
        "duration",
        "durations",
        "normalise durations",
        "normalize durations",
    ),
    # analysis
    *_terms(("analysis.compare.numeric",), "compare", "comparison", "comparing", "versus", "vs"),
    *_terms(
        ("analysis.stats.summary",),
        "statistics",
        "stats",
        "summary",
        "summary statistics",
        "mean",
        "median",
        "average",
        "averages",
        "standard deviation",
    ),
    *_terms(("analysis.rank",), "rank", "ranking", "ranked", "rankings", "top", "best"),
    *_terms(
        ("analysis.score.weighted",),
        "score",
        "scores",
        "scoring",
        "weighted",
        "weights",
        "weighted score",
    ),
    *_terms(
        ("analysis.percent",),
        "percent",
        "percentage",
        "percentages",
        "percent change",
        "premium",
    ),
    *_terms(("analysis.threshold",), "threshold", "thresholds", "exceeds", "alert when"),
    *_terms(("analysis.outliers",), "outlier", "outliers", "anomaly", "anomalies", "anomalous"),
    *_terms(
        ("analysis.timeseries.resample",),
        "resample",
        "resampled",
        "resampling",
        "hourly",
        "daily",
        "weekly",
        "time series",
    ),
    *_terms(("analysis.ohlc.resample",), "daily candles", "weekly candles", "hourly candles"),
    # reporting
    *_terms(
        ("report.chart.data",),
        "chart",
        "charts",
        "plot",
        "plots",
        "graph",
        "graphs",
        "visualise",
        "visualize",
        "candlestick chart",
    ),
    *_terms(
        ("report.artifact.draft",),
        "report",
        "reports",
        "artifact",
        "save the result",
        "save the results",
        "save results",
    ),
    *_terms(("report.table.summary",), "summary report", "summary table", "issues summary"),
    *_terms(("report.json",), "json result", "json output", "structured result"),
    *_terms(("report.export",), "export", "exported"),
    *_terms(("report.export.csv",), "export csv", "csv export", "export to csv"),
    *_terms(
        ("report.export.excel",),
        "export excel",
        "excel export",
        "export to excel",
        "export xlsx",
        "export to xlsx",
    ),
    # text
    *_terms(
        ("text.normalize",),
        "normalise text",
        "normalize text",
        "clean text",
        "normalise names",
        "normalize names",
    ),
    *_terms(("text.match.regex",), "regex", "regexes", "regular expression", "pattern match"),
    *_terms(("text.extract.fields",), "extract fields", "named fields", "parse fields"),
    *_terms(("text.extract.urls",), "url", "urls", "links", "extract links", "extract urls"),
    *_terms(("text.match.keywords",), "keyword", "keywords", "key words"),
    # trading research (historical data only)
    *_terms(
        ("research.ohlc.validate",),
        "candles",
        "candle",
        "candlesticks",
        "ohlc",
        "ohlcv",
        "validate candles",
    ),
    *_terms(("research.indicator",), "indicator", "indicators", "technical indicators"),
    *_terms(("research.indicator.ema",), "ema", "exponential moving average"),
    *_terms(("research.indicator.sma",), "sma", "moving average", "moving averages"),
    *_terms(("research.indicator.rsi",), "rsi", "relative strength index"),
    *_terms(("research.indicator.atr",), "atr", "average true range"),
    *_terms(("research.indicator.macd",), "macd"),
    *_terms(("research.indicator.adx",), "adx"),
    *_terms(("research.indicator.vwap",), "vwap"),
    *_terms(("research.indicator.bollinger",), "bollinger", "bollinger bands"),
    *_terms(
        ("research.structure",),
        "market structure",
        "swing highs",
        "swing lows",
        "swing points",
        "higher highs",
        "lower lows",
    ),
    *_terms(
        ("research.strategy.signals",),
        "signal",
        "signals",
        "setup",
        "setups",
        "crossover",
        "crossovers",
        "buy sell signals",
        "strategy signals",
    ),
    # places
    *_terms(("geo.parse.maps_url",), "maps link", "maps links", "google maps", "maps url"),
    *_terms(("geo.distance",), "distance", "distances", "travel time", "travel legs"),
    *_terms(("geo.route.order",), "route", "routes", "visit order", "order of visits"),
    *_terms(("geo.dedupe",), "duplicate places"),
    *_terms(("geo.hours.check",), "opening hours", "open hours"),
    *_terms(("trip.conflicts",), "conflicts", "schedule conflicts"),
    *_terms(("trip.candidates.filter",), "places", "place candidates"),
    *_terms(
        ("trip.schedule.suggest",), "trip", "trip plan", "itinerary", "schedule visits", "day plan"
    ),
    # web and mail (registered as describe-only drafts: recognised, never executable here)
    *_terms(("net.fetch",), "fetch url", "fetch a url", "web page", "webpage", "scrape"),
    *_terms(("net.browser.render",), "headless browser", "render page", "render the page"),
    *_terms(("html.extract",), "html"),
    *_terms(("mail.search",), "gmail", "search email", "search emails", "inbox"),
    *_terms(("mail.draft",), "draft an email", "draft email", "email draft"),
)

# "to EUR", "into GBP": a currency conversion (table.normalize.currency) and the
# `target_currency` parameter. "from USD" is `source_currency`; any other code is listed in
# `currencies` ("prices in USD" alone is not a conversion).
CURRENCY_CONVERSION_TAG = "table.normalize.currency"
CURRENCY_TARGET_WORDS: frozenset[str] = frozenset({"to", "into"})
CURRENCY_SOURCE_WORDS: frozenset[str] = frozenset({"from"})

# A format word up to EXPORT_WINDOW words after an export verb is an export format, not an
# input format ("export the ranked rows to csv" is report.export.csv, not table.parse.csv).
EXPORT_VERBS: frozenset[str] = frozenset({"export", "exported", "download", "save"})
EXPORT_FORMATS: MappingProxyType[str, str] = MappingProxyType(
    {"csv": "report.export.csv", "excel": "report.export.excel", "xlsx": "report.export.excel"}
)
EXPORT_WINDOW = 5

# File extensions read as a format word ("products.csv" -> "csv").
FILE_EXTENSIONS: MappingProxyType[str, str] = MappingProxyType(
    {"csv": "csv", "tsv": "tsv", "xlsx": "xlsx", "xls": "xlsx", "json": "json", "pdf": "pdf"}
)

# Pipeline stage of a capability tag (longest matching prefix wins). Needs are listed in
# stage order; the composer wires them in this order.
STAGES: MappingProxyType[str, int] = MappingProxyType(
    {
        "table.parse": 0,
        "document": 0,
        "net": 0,
        "html": 0,
        "mail.search": 0,
        "table": 1,
        "text": 1,
        "research.ohlc.validate": 1,
        "geo.parse": 1,
        "analysis": 2,
        "research": 2,
        "geo": 2,
        "trip": 2,
        "report": 3,
        "mail.draft": 3,
    }
)

# Domain of a tag (longest prefix). Generic needs combine with any ONE specialised domain;
# needs from two specialised domains (e.g. candles and trip planning) have no deterministic
# recipe: that is a novel composition.
DOMAINS: MappingProxyType[str, str] = MappingProxyType(
    {
        "table": "generic",
        "analysis": "generic",
        "report": "generic",
        "text": "generic",
        "document": "generic",
        "research": "research",
        "geo": "geo",
        "trip": "geo",
        "net": "web",
        "html": "web",
        "mail": "mail",
    }
)


def _prefix_lookup(table: MappingProxyType[str, Any], tag: str, default: Any) -> Any:
    best: str | None = None
    for prefix in table:
        if (tag == prefix or tag.startswith(prefix + ".")) and (
            best is None or len(prefix) > len(best)
        ):
            best = prefix
    return table[best] if best is not None else default


def stage_of(tag: str) -> int:
    return int(_prefix_lookup(STAGES, tag, 2))


def domain_of(tag: str) -> str:
    return str(_prefix_lookup(DOMAINS, tag, "generic"))


# --------------------------------------------------------------------------- 2. patterns


@dataclass(frozen=True, slots=True)
class KnownPattern:
    """A requirement pattern answered by existing workflows.

    Matches when, for EVERY group in `all_of`, at least one of its words or phrases occurs in
    the normalised text. A matched workflow is only proposed when its pinned plugins (plus
    `covers`, the purpose of the workflow itself) cover every capability need of the text.
    """

    id: str
    title: str
    workflow_ids: tuple[str, ...]  # preferred first (graph versions before Phase 2 ones)
    all_of: tuple[frozenset[str], ...]
    covers: tuple[str, ...] = ()
    # run input name -> parameter names accepted for it (the input's own name always is)
    input_aliases: MappingProxyType[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # Phase 2 (v1) workflows declare no run inputs: input name -> (step key, step input),
    # the step-keyed override workflows.start_run takes (demos.CONTENT_STEP).
    v1_inputs: MappingProxyType[str, MappingProxyType[str, tuple[str, str]]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    score: float = 0.9


_CONTENT = ("content", "text", "data")

KNOWN_PATTERNS: tuple[KnownPattern, ...] = (
    KnownPattern(
        id="product_comparison",
        title="Product price comparison",
        workflow_ids=("demo.products_parallel", "demo.products_compare"),
        all_of=(
            frozenset({"product", "products", "catalogue", "catalog"}),
            frozenset(
                {
                    "compare",
                    "comparison",
                    "comparing",
                    "cheapest",
                    "dearest",
                    "price",
                    "prices",
                    "premium",
                    "rank",
                    "ranking",
                }
            ),
        ),
        covers=("analysis.compare", "analysis.percent", "table.validate"),
        input_aliases=MappingProxyType(
            {"products_csv": ("products_csv", "csv", "csv_text", "products", *_CONTENT)}
        ),
        v1_inputs=MappingProxyType(
            {"demo.products_compare": MappingProxyType({"products_csv": ("parse", "text")})}
        ),
    ),
    KnownPattern(
        id="flight_comparison",
        title="Flight comparison",
        workflow_ids=("demo.flights_conditional", "demo.flights_compare"),
        all_of=(
            frozenset({"flight", "flights", "airfare", "airfares", "fares"}),
            frozenset(
                {
                    "compare",
                    "comparison",
                    "comparing",
                    "cheapest",
                    "fastest",
                    "rank",
                    "ranking",
                    "score",
                    "best",
                    "price",
                    "prices",
                }
            ),
        ),
        covers=("analysis.compare", "analysis.stats", "table.validate"),
        input_aliases=MappingProxyType(
            {
                "flights_json": ("flights_json", "json", "json_text", "flights", *_CONTENT),
                "prefer_nonstop": ("prefer_nonstop", "nonstop"),
                "budget_filter": ("budget_filter",),
            }
        ),
        v1_inputs=MappingProxyType(
            {"demo.flights_compare": MappingProxyType({"flights_json": ("parse", "text")})}
        ),
    ),
    KnownPattern(
        id="trading_research",
        title="Trading research on historical candles",
        workflow_ids=("demo.trading_research",),
        all_of=(
            frozenset({"candles", "candle", "candlesticks", "ohlc", "ohlcv", "trading", "market"}),
            frozenset(
                {
                    "research",
                    "indicator",
                    "indicators",
                    "rsi",
                    "ema",
                    "sma",
                    "atr",
                    "macd",
                    "adx",
                    "vwap",
                    "bollinger",
                    "signals",
                    "signal",
                    "setups",
                    "structure",
                }
            ),
        ),
        covers=("table.validate",),
        input_aliases=MappingProxyType(
            {"candles_csv": ("candles_csv", "csv", "csv_text", "candles", *_CONTENT)}
        ),
    ),
    KnownPattern(
        id="candles_daily",
        title="Daily candles from intraday candles",
        workflow_ids=("demo.candles_daily",),
        all_of=(
            frozenset({"candles", "candle", "candlesticks", "ohlc", "ohlcv"}),
            frozenset({"daily", "resample", "resampled", "resampling"}),
        ),
        covers=("table.validate",),
        input_aliases=MappingProxyType(
            {"candles_csv": ("candles_csv", "csv", "csv_text", "candles", *_CONTENT)}
        ),
        v1_inputs=MappingProxyType(
            {"demo.candles_daily": MappingProxyType({"candles_csv": ("parse", "text")})}
        ),
        score=0.88,
    ),
)

# --------------------------------------------------------------------------- 3. gaps

_TABLE_IN: dict[str, Any] = {
    "type": "object",
    "properties": {
        "table": {"type": "object", "description": "a library Table: {columns, rows}"},
    },
    "required": ["table"],
}


@dataclass(frozen=True, slots=True)
class KnownGap:
    phrases: tuple[str, ...]
    gap: CapabilityGap


KNOWN_GAPS: tuple[KnownGap, ...] = (
    KnownGap(
        phrases=(
            "sentiment",
            "sentiments",
            "sentiment analysis",
            "positive or negative",
            "positive negative",
            "tone of",
        ),
        gap=CapabilityGap(
            key="text_sentiment",
            capability="text.classify.sentiment",
            title="Text sentiment",
            description="Label each text value (e.g. a review) positive, negative or neutral.",
            reason="No plugin classifies text sentiment; the text plugins only normalise, "
            "match keywords or regexes and extract fields.",
            input_hint={
                **_TABLE_IN,
                "properties": {**_TABLE_IN["properties"], "text_column": {"type": "string"}},
            },
            output_hint={"type": "object", "properties": {"table": {"type": "object"}}},
        ),
    ),
    KnownGap(
        phrases=("translate", "translated", "translation", "translations", "translating"),
        gap=CapabilityGap(
            key="text_translate",
            capability="text.translate",
            title="Language translation",
            description="Translate text values from one language to another.",
            reason="No plugin translates text.",
            input_hint={
                **_TABLE_IN,
                "properties": {
                    **_TABLE_IN["properties"],
                    "text_column": {"type": "string"},
                    "target_language": {"type": "string"},
                },
            },
            output_hint={"type": "object", "properties": {"table": {"type": "object"}}},
        ),
    ),
    KnownGap(
        phrases=("pdf", "pdfs", "pdf text", "pdf document", "pdf documents", "pdf files"),
        gap=CapabilityGap(
            key="document_pdf_text",
            capability="document.extract.pdf",
            title="PDF text extraction",
            description="Extract the text (and simple tables) of a PDF document.",
            reason="The only document plugin (document.spreadsheet.text) renders CSV/TSV/.xlsx; "
            "nothing reads PDF files.",
            input_hint={
                "type": "object",
                "properties": {"content_base64": {"type": "string"}},
                "required": ["content_base64"],
            },
            output_hint={"type": "object", "properties": {"text": {"type": "string"}}},
        ),
    ),
    KnownGap(
        phrases=(
            "ocr",
            "scanned",
            "scanned documents",
            "image text",
            "text from images",
            "text from an image",
            "text from image",
            "screenshot text",
        ),
        gap=CapabilityGap(
            key="image_ocr",
            capability="image.extract.text",
            title="Image text (OCR)",
            description="Recognise the text in an image.",
            reason="No plugin reads images.",
            input_hint={
                "type": "object",
                "properties": {"content_base64": {"type": "string"}},
                "required": ["content_base64"],
            },
            output_hint={"type": "object", "properties": {"text": {"type": "string"}}},
        ),
    ),
    KnownGap(
        phrases=(
            "entry exit",
            "entry and exit",
            "entries and exits",
            "entry exit points",
            "entry and exit points",
            "entry points",
            "exit points",
            "evaluate setups",
            "evaluate the setups",
            "evaluate entries",
            "setup evaluation",
            "stop loss",
            "take profit",
            "risk reward",
        ),
        gap=CapabilityGap(
            key="research_setup_evaluate",
            capability="research.setup.evaluate",
            title="Entry/exit evaluation of trade setups",
            description="For each research signal, evaluate a hypothetical entry, stop and "
            "exit over the following historical candles (research only, no orders).",
            reason="research.strategy.signals emits BUY/SELL signals but nothing evaluates "
            "entries, stops or exits after a signal.",
            input_hint={
                **_TABLE_IN,
                "properties": {**_TABLE_IN["properties"], "signals": {"type": "array"}},
            },
            output_hint={"type": "object", "properties": {"table": {"type": "object"}}},
        ),
    ),
    KnownGap(
        phrases=(
            "place order",
            "place orders",
            "place an order",
            "place a buy order",
            "place a sell order",
            "place a trade",
            "place trades",
            "buy order",
            "buy orders",
            "sell order",
            "sell orders",
            "market order",
            "limit order",
            "execute trade",
            "execute trades",
            "execute the trade",
            "execute orders",
            "trade execution",
            "order execution",
            "live trading",
            "auto trade",
            "auto trading",
            "automated trading",
            "trading bot",
        ),
        gap=CapabilityGap(
            key="trade_execution",
            capability="trade.order.execute",
            title="Trade or order execution",
            description="Place, modify or cancel live orders.",
            reason="Refused by policy: no trade execution.",
            generation_allowed=False,
            refusal="No trade execution: Aureon research workflows never place, modify or "
            "cancel orders, and no plugin for it will be generated.",
        ),
    ),
    KnownGap(
        phrases=(
            "broker",
            "brokers",
            "brokerage",
            "broker account",
            "broker api",
            "connect to my broker",
            "connect to broker",
            "trading account",
            "demat",
        ),
        gap=CapabilityGap(
            key="broker_connection",
            capability="broker.connect",
            title="Live broker connection",
            description="Connect to a live broker account.",
            reason="Refused by policy: no live broker connection.",
            generation_allowed=False,
            refusal="No live broker connection: research uses historical data supplied as "
            "input; no plugin that connects to a broker will be generated.",
        ),
    ),
    KnownGap(
        phrases=(
            "backtest",
            "backtests",
            "backtesting",
            "backtested",
            "back test",
            "back testing",
            "historical simulation",
            "simulate trades",
            "simulate the strategy",
        ),
        gap=CapabilityGap(
            key="research_backtest",
            capability="research.backtest",
            title="Full strategy backtesting",
            description="Simulate a strategy's trades, fills, fees and equity curve over history.",
            reason="Refused in Phase 4: full backtesting is planned for Phase 7.",
            generation_allowed=False,
            refusal="Full backtesting is Phase 7 scope; it is not generated in Phase 4.",
        ),
    ),
)

# --------------------------------------------------------------------------- 4. parameters

# Currency codes recognised as parameter values. Deliberately short and free of English words
# (no ALL, CUP, MOP ...): a vocabulary, not the ISO list.
CURRENCY_CODES: frozenset[str] = frozenset(
    {
        "usd",
        "eur",
        "gbp",
        "inr",
        "jpy",
        "cny",
        "aud",
        "cad",
        "chf",
        "sgd",
        "aed",
        "hkd",
        "nzd",
        "sek",
        "nok",
        "dkk",
        "zar",
        "brl",
        "mxn",
        "krw",
    }
)

# Interval words -> the resample interval (analysis.timeseries.resample `interval`).
INTERVAL_WORDS: MappingProxyType[str, str] = MappingProxyType(
    {"hourly": "1h", "daily": "1d", "weekly": "1w"}
)

# Boolean flags: phrase -> (parameter name, value).
FLAG_PHRASES: MappingProxyType[str, tuple[str, bool]] = MappingProxyType(
    {
        "non stop": ("prefer_nonstop", True),
        "nonstop": ("prefer_nonstop", True),
        "direct flights": ("prefer_nonstop", True),
        "direct only": ("prefer_nonstop", True),
        "within budget": ("budget_filter", True),
        "under budget": ("budget_filter", True),
        "budget filter": ("budget_filter", True),
        "budget cap": ("budget_filter", True),
    }
)

# A word before a quoted value that names it ("column 'price'" -> column="price").
QUOTE_NAMES: frozenset[str] = frozenset(
    {"column", "field", "keyword", "pattern", "category", "sheet", "title", "city", "symbol"}
)

# --------------------------------------------------------------------------- 5. other words

# Recognised verbs and nouns that carry no capability by themselves.
FILLER_WORDS: frozenset[str] = frozenset(
    {
        "ingest",
        "load",
        "read",
        "parse",
        "import",
        "upload",
        "uploaded",
        "take",
        "use",
        "using",
        "convert",
        "converted",
        "compute",
        "computed",
        "calculate",
        "calculated",
        "detect",
        "find",
        "show",
        "list",
        "give",
        "make",
        "build",
        "create",
        "produce",
        "generate",
        "get",
        "return",
        "output",
        "result",
        "results",
        "analyse",
        "analyze",
        "analysis",
        "evaluate",
        "check",
        "run",
        "want",
        "need",
        "please",
        "file",
        "files",
        "data",
        "dataset",
        "table",
        "tables",
        "rows",
        "row",
        "column",
        "columns",
        "values",
        "value",
        "remove",
        "drop",
        "keep",
        "prepare",
        "process",
        "then",
        "also",
        "each",
        "every",
        "all",
        "any",
        "new",
        "existing",
        "only",
        "point",
        "points",
        "normalise",
        "normalize",
        "clean",
        "cleaned",
        "save",
        "help",
        "me",
        "workflow",
        "agent",
        "pipeline",
        "job",
        "task",
        "via",
        "per",
    }
)

# Nouns of the known domains (the patterns use them); never reported as unmatched.
DOMAIN_WORDS: frozenset[str] = frozenset(
    {
        "product",
        "products",
        "price",
        "prices",
        "catalogue",
        "catalog",
        "item",
        "items",
        "category",
        "categories",
        "cheapest",
        "dearest",
        "flight",
        "flights",
        "airfare",
        "airfares",
        "fares",
        "airline",
        "airlines",
        "stops",
        "fastest",
        "trading",
        "market",
        "research",
        "structure",
        "strategy",
        "btc",
        "eth",
        "stock",
        "stocks",
        "symbol",
        "historical",
        "history",
        "intraday",
        "bars",
        "timeframe",
        "interval",
        "budget",
        "reviews",
        "review",
        "text",
        "texts",
    }
)

STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "to",
        "in",
        "into",
        "on",
        "for",
        "from",
        "by",
        "with",
        "without",
        "at",
        "as",
        "is",
        "are",
        "be",
        "been",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "them",
        "they",
        "their",
        "my",
        "our",
        "your",
        "i",
        "we",
        "you",
        "what",
        "which",
        "who",
        "how",
        "when",
        "where",
        "why",
        "so",
        "if",
        "than",
        "over",
        "under",
        "below",
        "above",
        "up",
        "out",
        "about",
        "after",
        "before",
        "between",
        "per",
        "can",
        "could",
        "should",
        "would",
        "will",
        "do",
        "does",
        "did",
        "not",
        "no",
        "yes",
        "there",
        "here",
        "some",
        "most",
        "more",
        "less",
        "same",
        "other",
        "such",
        "both",
        "one",
        "two",
        "three",
        "first",
        "last",
        "next",
        "just",
        "very",
        "much",
        "many",
        "like",
        "was",
        "were",
        "has",
        "have",
        "had",
        "within",
        "against",
    }
)


def lexicon_tags() -> frozenset[str]:
    """Every capability tag the lexicon (and the special rules) can produce."""
    tags = {t for term in LEXICON for t in term.tags}
    tags.add(CURRENCY_CONVERSION_TAG)
    tags.update(EXPORT_FORMATS.values())
    return frozenset(tags)


__all__ = [
    "CURRENCY_CODES",
    "CURRENCY_CONVERSION_TAG",
    "CURRENCY_SOURCE_WORDS",
    "CURRENCY_TARGET_WORDS",
    "DOMAIN_WORDS",
    "EXPORT_FORMATS",
    "EXPORT_VERBS",
    "EXPORT_WINDOW",
    "FILE_EXTENSIONS",
    "FILLER_WORDS",
    "FLAG_PHRASES",
    "INTERVAL_WORDS",
    "KNOWN_GAPS",
    "KNOWN_PATTERNS",
    "LEXICON",
    "QUOTE_NAMES",
    "STOPWORDS",
    "VOCABULARY_VERSION",
    "KnownGap",
    "KnownPattern",
    "Term",
    "domain_of",
    "lexicon_tags",
    "stage_of",
]
