"""Workstream B: deterministic workflow composition, proposal validation and user edits.

No AI here, ever. Three entry points:

* `validate_definition(db, definition, *, settings)`: the builder's single gate for every
  proposal (composed, AI-designed or user-edited). It parses the raw JSON with
  `WorkflowDefinitionV2` (extra=forbid), runs the pure compiler for EVERY problem at once
  (`app.workflows.compiler`), validates step configs against the in-process plugin specs, and,
  only when all that passes, runs the DB-aware dry run `app.plugins.workflows.compile_v2`
  (pin verification, unified policy at stage="compile"). Nothing is written and nothing runs.
  It never raises for bad input: everything becomes a `CompileProblem`.
* `compose(resolution, *, params, plugins)`: deterministic recipes from the resolution's
  available capability needs to a v2 definition (see "Recipes" below). It never invents a
  data-dependent value: when a column name, a currency or a rule is unknown, it returns None
  and `compose_plan(...)` lists the exact parameters needed (`ComposeResult.missing`).
* `apply_edit(base, edit)`: a user revision (whole definition or a deterministic patch).

Builder policy (`builder_policy=True`, the default; codes added by this module)
-----------------------------------------------------------------------------
Builder workflows are Python-only and bounded. On top of the compiler's own codes:

* `python_only_required`: `python_only` must be true (the compiler then refuses an AI
  plugin with `python_only_ai_plugin`; no built-in has `ai_usage != none` today).
* `ai_calls_not_allowed`: `budget.max_ai_calls` must be present and 0.
* `budget_missing`: `budget.max_steps` and `budget.max_wall_seconds` are required.
* `budget_exceeds_cap`: `budget.max_steps <= 256`, `budget.max_wall_seconds <= 3600`.
* `side_effect_not_allowed`: a pinned version with side effect `internal_write`,
  `external_write` or `stop` (`artifact` is allowed: it writes only the run owner's
  `ai.artifacts` row through the side-effect ledger).
* `network_not_allowed`: a pinned version with `network != none` (every built-in with
  network is `worker` mode, which the compiler also refuses; this names the reason).
* `capability_not_active`: a step pins a `<generated namespace>.*` version that is missing
  or not active/deprecated (a generated draft). The step is listed in `blocked_steps` and
  the proposal is `blocked`, not `invalid`; the rest of the graph is still compiled against
  the draft's registered schemas (a what-if, never a runnable plan).
* `config_invalid`: a step config its plugin's config model refuses (every step reported;
  `compile_v2` stops at the first as `invalid_definition`).

Kept from the compiler / compile_v2 (not redefined): `invalid_definition`, `cycle`,
`unknown_plugin_version`, `plugin_not_active`, `plugin_not_eligible` (approval-gated or worker
mode), `python_only_ai_plugin`, `unbounded_foreach`, `incompatible_schema`, `missing_input`,
`unknown_ref`, `forward_ref`, `max_parallel_exceeded`, `too_many_steps`, `integrity_mismatch`,
`scope_not_allowed`, ... A published workflow being reused is validated with
`builder_policy=False` (the Phase 3 rules only).

Recipes (`compose`)
-------------------
Canonical stage order, one step per available need, wired with the real port names of the
built-ins (as app/plugins/demos.py does):

    ingest (csv | xlsx | json; csv+xlsx = two conditional ingests chosen by run input
            `source_format`, joined with `$first` / trigger_rule none_failed)
    -> names (text.normalize) -> dedupe -> filter -> currency (data.units.normalize)
    -> stats  ||  [group_min (aggregate) -> joined (join) -> compare] -> score -> rank
    -> chart || report (report.json.result) || artifact || summary

Parameters (structured, `params` over `resolution.params`; never guessed):

| name | type | needed by |
|---|---|---|
| `name_column` | string | names, chart (x axis) |
| `price_column` (alias `value_column`) | string | currency, stats, compare, rank, chart |
| `group_column` | string | compare (premium over the group's minimum) |
| `currency_column` or `currency` (ISO 4217) | string | currency (source currency) |
| `target_currency` (ISO 4217) | string | currency |
| `rates` | object | optional: literal rates; otherwise a required run input `rates` |
| `filter_where` | object | filter (a data.table.filter `where`) |
| `score_criteria` | array | score (analysis.score.weighted `criteria`) |
| `dedupe_keys` | array | optional (default: every column) |
| `rank_column`, `rank_descending` | string, bool | optional (value column, ascending) |
| `chart_kind` | `bar` / `line` | optional (default `bar`) |
| `sheet`, `records_path` | string | optional (xlsx sheet, JSON records path) |

Presentation-only defaults (rank direction ascending, method `min`, chart kind `bar`, casefold
name keys, 2 digits) are documented choices, not data; column names, currencies, rates, filter
rules and criteria are never defaulted. Every composed definition is `python_only: true`,
`budget.max_ai_calls: 0`, bounded (`max_steps`, `max_wall_seconds: 600`), `max_parallel: 3`,
id `builder.draft` (the publisher assigns the real id).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.builder.contracts import CompileProblem, CompileReport, ParamNeed, ProposalStatus
from app.plugins import catalogue as catalogue_mod
from app.plugins import registry
from app.plugins import workflows as plugin_workflows
from app.plugins.redact import digest
from app.workflows import compiler as wf_compiler
from app.workflows.definition import WorkflowDefinitionV2, canonical_definition

# --------------------------------------------------------------------------- policy constants

BUILDER_MAX_STEPS = 256
BUILDER_MAX_WALL_SECONDS = 3600
COMPOSED_WALL_SECONDS = 600
COMPOSED_MAX_PARALLEL = 3
DRAFT_WORKFLOW_ID = "builder.draft"
EXECUTABLE_LIFECYCLES = frozenset({"active", "deprecated"})
FORBIDDEN_SIDE_EFFECTS = frozenset({"internal_write", "external_write", "stop"})
_BLOCKABLE_CODES = frozenset({"unknown_plugin_version", "plugin_not_active"})
_STEP_IN_MESSAGE = re.compile(r"^step (?P<key>[a-z][a-z0-9_]{0,63}): ")
_MAX_PROBLEMS = 50

BUILDER_CODES = (
    "python_only_required",
    "ai_calls_not_allowed",
    "budget_missing",
    "budget_exceeds_cap",
    "side_effect_not_allowed",
    "network_not_allowed",
    "capability_not_active",
    "config_invalid",
)


def _problem(code: str, message: str, step: str | None = None) -> CompileProblem:
    return CompileProblem(code=code, message=message[:300], step=step)


# --------------------------------------------------------------------------- validation


def _pydantic_problems(raw: Any, exc: ValidationError) -> list[CompileProblem]:
    steps = raw.get("steps") if isinstance(raw, dict) else None
    out: list[CompileProblem] = []
    for err in exc.errors()[:20]:
        loc = tuple(err.get("loc", ()))
        step: str | None = None
        if len(loc) >= 2 and loc[0] == "steps" and isinstance(loc[1], int):
            if isinstance(steps, list) and loc[1] < len(steps) and isinstance(steps[loc[1]], dict):
                key = steps[loc[1]].get("key")
                step = key if isinstance(key, str) and len(key) <= 64 else None
        where = ".".join(str(x) for x in loc) or "definition"
        out.append(_problem("invalid_definition", f"{where}: {err.get('msg', 'invalid')}", step))
    return out


def _policy_problems(defn: WorkflowDefinitionV2) -> list[CompileProblem]:
    out: list[CompileProblem] = []
    if not defn.python_only:
        out.append(_problem("python_only_required", "builder workflows must be python_only"))
    b = defn.budget
    if b.max_ai_calls is None or b.max_ai_calls != 0:
        out.append(_problem("ai_calls_not_allowed", "budget.max_ai_calls must be 0"))
    if b.max_steps is None:
        out.append(_problem("budget_missing", "budget.max_steps is required"))
    elif b.max_steps > BUILDER_MAX_STEPS:
        out.append(_problem("budget_exceeds_cap", f"budget.max_steps <= {BUILDER_MAX_STEPS}"))
    if b.max_wall_seconds is None:
        out.append(_problem("budget_missing", "budget.max_wall_seconds is required"))
    elif b.max_wall_seconds > BUILDER_MAX_WALL_SECONDS:
        out.append(
            _problem("budget_exceeds_cap", f"budget.max_wall_seconds <= {BUILDER_MAX_WALL_SECONDS}")
        )
    return out


def _config_problems(defn: WorkflowDefinitionV2) -> list[CompileProblem]:
    out: list[CompileProblem] = []
    cat = catalogue_mod.current()
    for st in defn.steps:
        pid, _, version = st.plugin.partition("@")
        spec = cat.get(pid, version)
        if spec is None:
            continue
        try:
            spec.config_model.model_validate(st.config)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(x) for x in first.get("loc", ())) or "config"
            out.append(
                _problem(
                    "config_invalid",
                    f"config has {exc.error_count()} problem(s); first at {loc}: "
                    f"{first.get('msg', '')}",
                    st.key,
                )
            )
    return out


def _from_workflow_error(exc: plugin_workflows.WorkflowError) -> CompileProblem:
    message = str(exc.message or exc.code)
    m = _STEP_IN_MESSAGE.match(message)
    return _problem(exc.code, message, m.group("key") if m else None)


def _stub_info(ref: str, row: Any) -> wf_compiler.PluginInfo:
    """A what-if PluginInfo for a blocked generated step: its registered schemas (or
    unconstrained when no row exists) as if active, so the rest of the graph is still checked
    against them. Never used to build a runnable plan."""
    pid, _, version = ref.partition("@")
    return wf_compiler.PluginInfo(
        plugin_id=pid,
        version=version,
        checksum=getattr(row, "checksum", "") or "",
        lifecycle="active",
        approval_required=False,
        execution_mode="sandbox",
        ai_usage="none",
        idempotent=True,
        side_effect="none",
        timeout_seconds=int(getattr(row, "timeout_seconds", 30) or 30),
        input_schema=dict(getattr(row, "input_schema", None) or {}),
        output_schema=dict(getattr(row, "output_schema", None) or {}),
    )


async def validate_definition(
    db: AsyncSession,
    definition: Any,
    *,
    settings: Any,
    generated_namespace: str = "gen",
    builder_policy: bool = True,
) -> CompileReport:
    """Dry-run validation of a proposed v2 definition. Never raises for bad input; never
    writes, never runs anything. `settings` is the app Settings (compile limits)."""
    if not isinstance(definition, dict):
        return CompileReport(
            ok=False, problems=[_problem("invalid_definition", "a definition is a JSON object")]
        )
    try:
        defn = WorkflowDefinitionV2.model_validate(definition)
    except ValidationError as exc:
        return CompileReport(ok=False, problems=_pydantic_problems(definition, exc))

    definition_sha = digest(canonical_definition(defn))
    refs = wf_compiler.plugin_refs(defn)
    rows: dict[str, Any] = {}
    for ref in refs:
        try:
            pid, version = registry.parse_ref(ref)
        except registry.RegistryError:
            continue
        row = await registry.get_version(db, pid, version)
        if row is not None:
            rows[ref] = row
    infos = await plugin_workflows.plugin_infos(db, refs)

    problems: list[CompileProblem] = []
    if builder_policy:
        problems += _policy_problems(defn)

    prefix = generated_namespace + "."
    blocked: list[str] = []
    blocked_refs: set[str] = set()
    side_effects: dict[str, str] = {}
    for st in defn.steps:
        row = rows.get(st.plugin)
        if st.plugin.startswith(prefix) and (
            row is None or row.lifecycle not in EXECUTABLE_LIFECYCLES
        ):
            blocked.append(st.key)
            blocked_refs.add(st.plugin)
            state = "not registered" if row is None else row.lifecycle
            problems.append(
                _problem(
                    "capability_not_active",
                    f"{st.plugin} is a generated capability ({state}); it runs only after "
                    "sandbox validation and approval",
                    st.key,
                )
            )
            continue
        if row is None:
            continue
        side_effects[st.key] = row.side_effect
        if builder_policy and row.side_effect in FORBIDDEN_SIDE_EFFECTS:
            problems.append(
                _problem(
                    "side_effect_not_allowed",
                    f"{st.plugin} has side effect {row.side_effect}",
                    st.key,
                )
            )
        if builder_policy and row.network != "none":
            problems.append(
                _problem("network_not_allowed", f"{st.plugin} has network {row.network}", st.key)
            )

    # The pure compiler, with every problem. Blocked generated steps compile as what-if stubs.
    what_if = dict(infos)
    for ref in blocked_refs:
        what_if[ref] = _stub_info(ref, rows.get(ref))
    compiled: wf_compiler.CompiledWorkflow | None = None
    try:
        compiled = wf_compiler.compile_workflow(
            defn, what_if, plugin_workflows.compile_limits(settings)
        )
    except wf_compiler.CompileError as exc:
        for p in exc.problems:
            if p.step in blocked and p.code in _BLOCKABLE_CODES:
                continue
            problems.append(_problem(p.code, p.message, p.step))
    problems += _config_problems(defn)

    permissions: set[str] = set()
    for row in rows.values():
        permissions.update(row.permissions or ())
    report = CompileReport(
        ok=False,
        definition_sha256=definition_sha,
        levels=compiled.plan["levels"] if compiled is not None else [],
        plugins=sorted(refs),
        permissions=sorted(permissions),
        side_effects=dict(sorted(side_effects.items())),
        python_only=defn.python_only,
        blocked_steps=blocked,
    )
    if problems or blocked:
        report.problems = problems[:_MAX_PROBLEMS]
        return report

    # Everything the pure checks can see passed: the DB-aware dry run (pins, policy).
    try:
        real = await plugin_workflows.compile_v2(db, defn, settings=settings)
    except plugin_workflows.WorkflowError as exc:
        report.problems = [_from_workflow_error(exc)]
        return report
    except Exception as exc:  # never raise for bad input (e.g. a malformed pin)
        report.problems = [_problem("invalid_definition", type(exc).__name__)]
        return report
    report.ok = True
    report.plan_sha256 = real.plan_sha256
    report.definition_sha256 = real.definition_sha256
    report.levels = real.plan["levels"]
    report.plugins = sorted(real.plan.get("plugins") or {})
    return report


def proposal_status(report: CompileReport) -> ProposalStatus:
    """valid / blocked (only generated drafts stand in the way) / invalid."""
    if report.ok:
        return ProposalStatus.valid
    if report.blocked_steps and all(p.code == "capability_not_active" for p in report.problems):
        return ProposalStatus.blocked
    return ProposalStatus.invalid


# --------------------------------------------------------------------------- plugin facts


@dataclass(frozen=True, slots=True)
class PluginFacts:
    """What the builder may know about one registered plugin version (no source, no paths,
    no checksums, no secrets)."""

    ref: str
    plugin_id: str
    version: str
    name: str
    description: str
    category: str
    capabilities: tuple[str, ...]
    lifecycle: str
    execution_mode: str
    side_effect: str
    network: str
    ai_usage: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    config_schema: dict[str, Any] = field(default_factory=dict)
    reuse: int = 0

    @property
    def eligible(self) -> bool:
        """Usable in a builder workflow today (Python-only, no network, no write side effect,
        runnable executor, executable lifecycle)."""
        return (
            self.lifecycle in EXECUTABLE_LIFECYCLES
            and self.execution_mode in wf_compiler.RUNNABLE_MODES
            and self.side_effect not in FORBIDDEN_SIDE_EFFECTS
            and self.network == "none"
            and self.ai_usage == "none"
        )


def facts_from_specs(
    specs: Iterable[Any], *, lifecycle: str | None = None
) -> dict[str, PluginFacts]:
    """Pure: facts from in-process PluginSpecs (lifecycle: as given, else active for
    executable built-ins and draft otherwise)."""
    out: dict[str, PluginFacts] = {}
    for spec in specs:
        schemas = spec.schemas()
        lc = lifecycle or ("active" if registry.is_builtin_executable(spec) else "draft")
        out[spec.ref] = PluginFacts(
            ref=spec.ref,
            plugin_id=spec.plugin_id,
            version=spec.version,
            name=spec.name,
            description=spec.description,
            category=str(spec.category.value),
            capabilities=tuple(sorted(spec.capabilities)),
            lifecycle=lc,
            execution_mode=str(spec.execution_mode.value),
            side_effect=str(spec.side_effect.value),
            network=str(spec.security.network.value),
            ai_usage=spec.ai_usage,
            input_schema=schemas["input"],
            output_schema=schemas["output"],
            config_schema=schemas["config"],
        )
    return out


async def load_plugin_facts(
    db: AsyncSession, *, lifecycles: frozenset[str] | None = EXECUTABLE_LIFECYCLES
) -> dict[str, PluginFacts]:
    """Facts of the registered versions (default: active and deprecated), by ref."""
    from app.models.plugins import Plugin, PluginVersion

    stmt = select(PluginVersion, Plugin).join(Plugin, Plugin.id == PluginVersion.plugin_id)
    if lifecycles is not None:
        stmt = stmt.where(PluginVersion.lifecycle.in_(sorted(lifecycles)))
    out: dict[str, PluginFacts] = {}
    for v, p in (await db.execute(stmt)).all():
        ref = f"{v.plugin_id}@{v.version}"
        out[ref] = PluginFacts(
            ref=ref,
            plugin_id=v.plugin_id,
            version=v.version,
            name=p.name,
            description=p.description,
            category=p.category,
            capabilities=tuple(sorted(p.capabilities or [])),
            lifecycle=v.lifecycle,
            execution_mode=v.execution_mode,
            side_effect=v.side_effect,
            network=v.network,
            ai_usage=v.ai_usage,
            input_schema=dict(v.input_schema or {}),
            output_schema=dict(v.output_schema or {}),
            config_schema=dict(v.config_schema or {}),
        )
    return dict(sorted(out.items()))


def _available(plugins: Mapping[str, Any], ref: str) -> bool:
    if ref not in plugins:
        return False
    lifecycle = getattr(plugins[ref], "lifecycle", None)
    if lifecycle is None and isinstance(plugins[ref], Mapping):
        lifecycle = plugins[ref].get("lifecycle")
    return lifecycle is None or lifecycle in EXECUTABLE_LIFECYCLES


# --------------------------------------------------------------------------- recipes

# capability tag -> (role, canonical plugin id). Versions are the ones whose ports and config
# these recipes were written against.
ROLE_OF_TAG: dict[str, tuple[str, str]] = {
    "table.parse.csv": ("ingest_csv", "data.csv.parse"),
    "table.parse.excel": ("ingest_xlsx", "data.excel.parse"),
    "table.parse.json": ("ingest_json", "data.json.parse"),
    "text.normalize": ("names", "text.normalize"),
    "table.dedupe": ("dedupe", "data.table.dedupe"),
    "table.filter": ("filter", "data.table.filter"),
    "table.normalize.currency": ("currency", "data.units.normalize"),
    "analysis.stats.summary": ("stats", "analysis.stats.summary"),
    "analysis.compare.numeric": ("compare", "analysis.compare.numeric"),
    "analysis.score.weighted": ("score", "analysis.score.weighted"),
    "analysis.rank": ("rank", "analysis.rank"),
    "report.chart.data": ("chart", "report.chart.data"),
    "report.json": ("report", "report.json.result"),
    "report.artifact.draft": ("artifact", "report.artifact.draft"),
    "report.table.summary": ("summary", "report.table.summary"),
}
# Needs a recipe absorbs as helpers of another role (only valid alongside it).
ABSORBED_BY: dict[str, str] = {"table.aggregate": "compare", "table.join": "compare"}
SUPPORTED_VERSIONS: dict[str, tuple[str, ...]] = {
    "data.csv.parse": ("1.0.0",),
    "data.excel.parse": ("1.0.0",),
    "data.json.parse": ("1.0.0",),
    "text.normalize": ("1.0.0",),
    "data.table.dedupe": ("1.0.0",),
    "data.table.filter": ("1.1.0", "1.0.0"),
    "data.units.normalize": ("1.0.0",),
    "analysis.stats.summary": ("1.0.0",),
    "analysis.compare.numeric": ("1.0.0",),
    "analysis.score.weighted": ("1.0.0",),
    "analysis.rank": ("1.0.0",),
    "report.chart.data": ("1.0.0",),
    "report.json.result": ("1.0.0",),
    "report.artifact.draft": ("1.0.0",),
    "report.table.summary": ("1.0.0",),
    "data.table.aggregate": ("1.0.0",),
    "data.table.join": ("1.0.0",),
    "data.table.map_columns": ("1.0.0",),
}
# Plugins whose whole output is `{table}` (usable as report.json.result `tables`).
TABLE_ONLY_OUTPUT = frozenset(
    {
        "analysis.rank",
        "analysis.compare.numeric",
        "analysis.score.weighted",
        "data.table.aggregate",
        "data.table.map_columns",
    }
)
ROLE_ORDER = (
    "ingest_csv",
    "ingest_xlsx",
    "ingest_json",
    "names",
    "dedupe",
    "filter",
    "currency",
    "stats",
    "compare",
    "score",
    "rank",
    "chart",
    "report",
    "artifact",
    "summary",
)
_ISO = re.compile(r"^[A-Z]{3}$")
_COLUMN_PARAMS = ("name_column", "price_column", "group_column", "currency_column", "rank_column")


@dataclass
class ComposeResult:
    definition: dict[str, Any] | None
    missing: list[ParamNeed] = field(default_factory=list)  # parameters the user must give
    problems: list[CompileProblem] = field(default_factory=list)  # no recipe / unavailable
    roles: list[str] = field(default_factory=list)


def _merged_params(resolution: Any, params: Mapping[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for p in getattr(resolution, "params", []) or []:
        merged[p.name] = p.value
    merged.update(dict(params or {}))
    if "price_column" not in merged and "value_column" in merged:
        merged["price_column"] = merged["value_column"]
    return merged


def _pick_ref(need: Any, plugin_id: str) -> str | None:
    """The highest supported version of `plugin_id` among the need's matches."""
    supported = SUPPORTED_VERSIONS.get(plugin_id, ())
    for version in supported:
        for m in need.plugins:
            if m.plugin_id == plugin_id and m.version == version:
                if m.lifecycle in EXECUTABLE_LIFECYCLES:
                    return str(m.ref)
    return None


def _aux_ref(plugins: Mapping[str, Any], plugin_id: str) -> str | None:
    for version in SUPPORTED_VERSIONS.get(plugin_id, ()):
        ref = f"{plugin_id}@{version}"
        if _available(plugins, ref):
            return ref
    return None


class _Src:
    """Where the current table comes from: one step, or the first of two optional ingests."""

    def __init__(self, keys: list[str], *, first: bool = False) -> None:
        self.keys = keys
        self.first = first

    def bind(self, name: str, step: dict[str, Any], *, path: str = "table") -> None:
        step["depends_on"] = sorted(set(step.get("depends_on", [])) | set(self.keys))
        if self.first:
            step.setdefault("inputs", {})[name] = {
                "$first": [f"step:{k}.{path}" for k in self.keys]
            }
            step["trigger_rule"] = "none_failed"
        else:
            step.setdefault("input_refs", {})[name] = f"step:{self.keys[0]}.{path}"


def compose_plan(
    resolution: Any,
    *,
    params: Mapping[str, Any] | None,
    plugins: Mapping[str, Any],
    title: str | None = None,
    description: str = "",
) -> ComposeResult:
    """Deterministic recipe. Returns the definition, or None with the exact missing
    parameters / unsupported needs."""
    res = ComposeResult(definition=None)
    p = _merged_params(resolution, params)

    # --- roles from the available needs ------------------------------------------------------
    roles: dict[str, str] = {}
    absorbed: list[str] = []
    for need in getattr(resolution, "needs", []) or []:
        if need.status != "available":
            res.problems.append(
                _problem("capability_unavailable", f"{need.capability} is {need.status}")
            )
            continue
        if need.capability in ABSORBED_BY:
            absorbed.append(need.capability)
            continue
        target = ROLE_OF_TAG.get(need.capability)
        if target is None:
            res.problems.append(
                _problem("no_recipe", f"no deterministic recipe uses {need.capability}")
            )
            continue
        role, pid = target
        ref = _pick_ref(need, pid)
        if ref is None:
            res.problems.append(
                _problem(
                    "no_recipe", f"{need.capability}: {pid} at a supported version is not available"
                )
            )
            continue
        roles.setdefault(role, ref)
    for tag in absorbed:
        if ABSORBED_BY[tag] not in roles:
            res.problems.append(
                _problem("no_recipe", f"{tag} is composed only as part of a comparison")
            )
    ingests = [r for r in ("ingest_csv", "ingest_xlsx", "ingest_json") if r in roles]
    if not ingests:
        res.problems.append(_problem("no_ingest", "no ingest capability (csv, excel or json)"))
    if "ingest_json" in roles and len(ingests) > 1:
        res.problems.append(_problem("no_recipe", "json ingest is not combined with csv/excel"))
    res.roles = [r for r in ROLE_ORDER if r in roles]

    # --- parameters --------------------------------------------------------------------------
    def need_param(name: str, typ: str, why: str) -> None:
        if name not in p or p[name] in (None, "", [], {}):
            if all(m.name != name for m in res.missing):
                res.missing.append(
                    ParamNeed(name=name, type=typ, required=True, description=f"needed by {why}")
                )

    for name in _COLUMN_PARAMS:
        if name in p and p[name] is not None:
            if not isinstance(p[name], str) or not 1 <= len(p[name]) <= 120:
                res.problems.append(_problem("invalid_param", f"{name} is a column name"))
    value_roles: list[str] = [r for r in ("currency", "stats", "compare", "chart") if r in roles]
    if "rank" in roles and not p.get("rank_column"):
        value_roles.append("rank")
    if value_roles:
        need_param("price_column", "string", ", ".join(value_roles))
    if "names" in roles:
        need_param("name_column", "string", "names")
    if "chart" in roles:
        need_param("name_column", "string", "chart")
    if "compare" in roles:
        need_param("group_column", "string", "compare")
    if "currency" in roles:
        if not p.get("currency_column") and not p.get("currency"):
            need_param("currency_column", "string", "currency (or give `currency`)")
        need_param("target_currency", "string", "currency")
        for name in ("currency", "target_currency"):
            v = p.get(name)
            if v and (not isinstance(v, str) or not _ISO.match(v)):
                res.problems.append(_problem("invalid_param", f"{name} is an ISO 4217 code"))
        rates = p.get("rates")
        if rates is not None and (
            not isinstance(rates, dict)
            or not all(
                isinstance(k, str) and isinstance(v, int | float) and not isinstance(v, bool)
                for k, v in rates.items()
            )
        ):
            res.problems.append(_problem("invalid_param", "rates maps currency codes to numbers"))
    if "filter" in roles:
        need_param("filter_where", "object", "filter")
        if p.get("filter_where") is not None and not isinstance(p["filter_where"], dict):
            res.problems.append(_problem("invalid_param", "filter_where is an object"))
    if "score" in roles:
        need_param("score_criteria", "array", "score")
        if p.get("score_criteria") is not None and not isinstance(p["score_criteria"], list):
            res.problems.append(_problem("invalid_param", "score_criteria is a list"))
    if p.get("chart_kind") not in (None, "bar", "line"):
        res.problems.append(_problem("invalid_param", "chart_kind is bar or line"))

    # --- helpers that must be available -------------------------------------------------------
    aux: dict[str, str] = {}
    wanted_aux: list[str] = []
    if "compare" in roles:
        wanted_aux += ["data.table.aggregate", "data.table.join"]
    if "chart" in roles:
        wanted_aux.append("report.artifact.draft")
    for pid in wanted_aux:
        ref = roles.get("artifact") if pid == "report.artifact.draft" else None
        ref = ref or _aux_ref(plugins, pid)
        if ref is None:
            res.problems.append(_problem("plugin_unavailable", f"{pid} is not available"))
        else:
            aux[pid] = ref
    if res.missing or res.problems:
        return res

    # --- build ---------------------------------------------------------------------------------
    title = (title or "Builder workflow").strip()[:200] or "Builder workflow"
    steps: list[dict[str, Any]] = []
    inputs: dict[str, dict[str, Any]] = {}

    def add(key: str, ref: str, **kw: Any) -> dict[str, Any]:
        st: dict[str, Any] = {"key": key, "plugin": ref, **kw}
        steps.append(st)
        return st

    # ingest
    if "ingest_json" in roles:
        inputs["data_json"] = {"type": "string", "description": "JSON document text"}
        cfg = {"records_path": p["records_path"]} if p.get("records_path") else {}
        add("ingest", roles["ingest_json"], inputs={"text": {"$input": "data_json"}}, config=cfg)
        src = _Src(["ingest"])
    elif len(ingests) == 2:
        inputs["source_format"] = {
            "type": "string",
            "default": "csv",
            "description": "csv or xlsx: which content input this run uses",
        }
        inputs["data_csv"] = {"type": "string", "default": "", "description": "CSV text"}
        inputs["data_xlsx_base64"] = {
            "type": "string",
            "default": "",
            "description": ".xlsx workbook, base64",
        }
        add(
            "ingest_csv",
            roles["ingest_csv"],
            inputs={"text": {"$input": "data_csv"}},
            when={"op": "eq", "args": [{"input": "source_format"}, "csv"]},
        )
        xcfg = {"sheet": p["sheet"]} if p.get("sheet") else {}
        add(
            "ingest_xlsx",
            roles["ingest_xlsx"],
            inputs={"content_base64": {"$input": "data_xlsx_base64"}},
            when={"op": "eq", "args": [{"input": "source_format"}, "xlsx"]},
            config=xcfg,
        )
        src = _Src(["ingest_csv", "ingest_xlsx"], first=True)
    elif "ingest_xlsx" in roles:
        inputs["data_xlsx_base64"] = {"type": "string", "description": ".xlsx workbook, base64"}
        xcfg = {"sheet": p["sheet"]} if p.get("sheet") else {}
        add(
            "ingest",
            roles["ingest_xlsx"],
            inputs={"content_base64": {"$input": "data_xlsx_base64"}},
            config=xcfg,
        )
        src = _Src(["ingest"])
    else:
        inputs["data_csv"] = {"type": "string", "description": "CSV text"}
        add("ingest", roles["ingest_csv"], inputs={"text": {"$input": "data_csv"}})
        src = _Src(["ingest"])
    last_plugin = ""

    def chain(key: str, role_ref: str, config: dict[str, Any], **kw: Any) -> None:
        nonlocal src, last_plugin
        st = add(key, role_ref, config=config, **kw)
        src.bind("table", st)
        src = _Src([key])
        last_plugin = role_ref.partition("@")[0]

    # preparation
    if "names" in roles:
        chain(
            "names",
            roles["names"],
            {"column": p["name_column"], "case": "casefold", "target": "name_key"},
        )
    if "dedupe" in roles:
        keys = p.get("dedupe_keys")
        chain("dedupe", roles["dedupe"], {"keys": list(keys)} if keys else {})
    if "filter" in roles:
        chain("filter", roles["filter"], {"where": p["filter_where"]})
    value_col = p.get("price_column")
    if "currency" in roles:
        target_ccy = p["target_currency"]
        conv: dict[str, Any] = {
            "kind": "currency",
            "column": value_col,
            "to": target_ccy,
            "target": f"{value_col}_{target_ccy.lower()}",
        }
        if p.get("currency_column"):
            conv["currency_column"] = p["currency_column"]
        else:
            conv["currency"] = p["currency"]
        if isinstance(p.get("rates"), dict):
            rates_in: Any = dict(p["rates"])
        else:
            inputs["rates"] = {
                "type": "object",
                "description": "currency code -> value of one unit in a common base currency",
            }
            rates_in = {"$input": "rates"}
        chain("currency", roles["currency"], {"conversions": [conv]}, inputs={"rates": rates_in})
        value_col = conv["target"]
    prepared = src

    # analysis: stats in parallel with the comparison chain
    if "stats" in roles:
        st = add("stats", roles["stats"], config={"columns": [value_col]})
        prepared.bind("table", st)
    if "compare" in roles:
        group = p["group_column"]
        min_col = f"{value_col}_group_min"
        gm = add(
            "group_min",
            aux["data.table.aggregate"],
            config={
                "group_by": [group],
                "aggregations": [{"op": "min", "column": value_col, "name": min_col}],
            },
        )
        prepared.bind("table", gm)
        jn = add(
            "joined",
            aux["data.table.join"],
            depends_on=["group_min"],
            input_refs={"right": "step:group_min.table"},
            config={"on": [group], "how": "left"},
        )
        prepared.bind("left", jn)
        src = _Src(["joined"])
        chain(
            "compare",
            roles["compare"],
            {
                "comparisons": [
                    {
                        "left": value_col,
                        "right": min_col,
                        "diff_name": f"{value_col}_premium",
                        "pct_name": f"{value_col}_premium_pct",
                        "digits": 2,
                    }
                ]
            },
        )
    if "score" in roles:
        chain(
            "score",
            roles["score"],
            {"criteria": p["score_criteria"], "target": "score", "rank_target": "score_rank"},
        )
    if "rank" in roles:
        col = p.get("rank_column") or value_col
        chain(
            "rank",
            roles["rank"],
            {
                "column": col,
                "descending": bool(p.get("rank_descending", False)),
                "method": "min",
                "target": f"{col}_rank",
            },
        )
    final = src

    # reporting
    if "chart" in roles:
        ch = add(
            "chart",
            roles["chart"],
            config={
                "kind": p.get("chart_kind") or "bar",
                "x": p["name_column"],
                "series": [value_col],
                "title": title,
            },
        )
        final.bind("table", ch)
        add(
            "chart_artifact",
            aux["report.artifact.draft"],
            depends_on=["chart"],
            inputs={"kind": "chart", "title": f"{title}: chart"[:200]},
            input_refs={"data": "step:chart"},
        )
    if "report" in roles:
        tables_src = final
        if final.first or last_plugin not in TABLE_ONLY_OUTPUT:
            mc_ref = _aux_ref(plugins, "data.table.map_columns")
            if mc_ref is None:
                return ComposeResult(
                    definition=None,
                    problems=[
                        _problem("plugin_unavailable", "data.table.map_columns is not available")
                    ],
                    roles=res.roles,
                )
            mc = add("final", mc_ref, config={})
            final.bind("table", mc)
            tables_src = _Src(["final"])
        rp = add(
            "report",
            roles["report"],
            inputs={"title": title, "summary": (description or title)[:5000]},
            input_refs={"tables": f"step:{tables_src.keys[0]}"},
            depends_on=list(tables_src.keys),
        )
        if "stats" in roles:
            rp["input_refs"]["data"] = "step:stats"
            rp["depends_on"] = sorted(set(rp["depends_on"]) | {"stats"})
    if "artifact" in roles:
        ar = add(
            "artifact",
            roles["artifact"],
            inputs={"kind": "table", "title": title},
        )
        final.bind("data", ar)
    if "summary" in roles:
        sm = add("summary", roles["summary"], config={"title": title})
        final.bind("table", sm)

    for st in steps:
        if "depends_on" in st:
            st["depends_on"] = sorted(set(st["depends_on"]))
    res.definition = {
        "schema_version": 2,
        "id": DRAFT_WORKFLOW_ID,
        "title": title,
        "description": (description or "")[:2000],
        "python_only": True,
        "max_parallel": COMPOSED_MAX_PARALLEL,
        "budget": {
            "max_steps": min(BUILDER_MAX_STEPS, max(16, 2 * len(steps))),
            "max_wall_seconds": COMPOSED_WALL_SECONDS,
            "max_ai_calls": 0,
        },
        "inputs": inputs,
        "steps": steps,
    }
    return res


def compose(
    resolution: Any,
    *,
    params: Mapping[str, Any] | None,
    plugins: Mapping[str, Any],
    title: str | None = None,
    description: str = "",
) -> dict[str, Any] | None:
    """The deterministic definition, or None (see `compose_plan` for why)."""
    return compose_plan(
        resolution, params=params, plugins=plugins, title=title, description=description
    ).definition


def compose_problems(
    resolution: Any, *, params: Mapping[str, Any] | None, plugins: Mapping[str, Any]
) -> list[ParamNeed]:
    """The exact parameters a composition still needs (empty when it composes or when it
    fails for another reason, see `compose_plan(...).problems`)."""
    return compose_plan(resolution, params=params, plugins=plugins).missing


# --------------------------------------------------------------------------- user edits


class EditError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


STEP_EDITABLE = frozenset(
    {
        "name",
        "plugin",
        "depends_on",
        "inputs",
        "input_refs",
        "config",
        "when",
        "trigger_rule",
        "foreach",
        "retry",
        "timeout_seconds",
        "on_failure",
    }
)
WORKFLOW_EDITABLE = frozenset(
    {"title", "description", "python_only", "max_parallel", "budget", "inputs"}
)
MAX_EDIT_OPS = 64
_SEG = re.compile(r"^[A-Za-z0-9_$]{1,64}$")


def _set_path(target: Any, path: list[str], value: Any, *, remove: bool) -> None:
    cur = target
    for i, seg in enumerate(path):
        last = i == len(path) - 1
        if isinstance(cur, list):
            if not seg.isdigit() or int(seg) >= len(cur):
                raise EditError("invalid_edit", f"no list index {seg}")
            idx = int(seg)
            if last:
                if remove:
                    cur.pop(idx)
                else:
                    cur[idx] = value
                return
            cur = cur[idx]
            continue
        if not isinstance(cur, dict):
            raise EditError("invalid_edit", f"cannot descend into {seg}")
        if last:
            if remove:
                cur.pop(seg, None)
            else:
                cur[seg] = value
            return
        if seg not in cur or cur[seg] is None:
            cur[seg] = {}
        cur = cur[seg]


def apply_edit(base: Mapping[str, Any], edit: Mapping[str, Any]) -> dict[str, Any]:
    """A user revision -> a new definition (the caller always revalidates it).

    * a whole definition (`schema_version` present): returned as is (a copy);
    * a patch `{"remove_steps": [key], "add_steps": [step], "set": [{"step": key | None,
      "path": "config.column", "value": v} | {..., "remove": true}]}`, applied in that order.
      `step` None edits a workflow field (title, description, python_only, max_parallel,
      budget, inputs); never `id`, `schema_version`, `steps` or a step `key`. Removing a
      step also drops it from every `depends_on` (refs to it stay and fail validation).

    Raises EditError(code="invalid_edit") for a malformed patch."""
    if not isinstance(edit, Mapping):
        raise EditError("invalid_edit", "an edit is a JSON object")
    if "schema_version" in edit:
        return copy.deepcopy(dict(edit))
    unknown = set(edit) - {"set", "remove_steps", "add_steps"}
    if unknown or not edit:
        raise EditError("invalid_edit", f"unknown edit keys {sorted(unknown)[:5]}")
    out = copy.deepcopy(dict(base))
    steps = out.get("steps")
    if not isinstance(steps, list):
        raise EditError("invalid_edit", "base definition has no steps")
    remove = edit.get("remove_steps") or []
    add = edit.get("add_steps") or []
    sets = edit.get("set") or []
    if not all(isinstance(x, list) for x in (remove, add, sets)):
        raise EditError("invalid_edit", "set, remove_steps and add_steps are lists")
    if len(remove) + len(add) + len(sets) > MAX_EDIT_OPS:
        raise EditError("invalid_edit", f"at most {MAX_EDIT_OPS} operations")

    if remove:
        gone = {k for k in remove if isinstance(k, str)}
        keys = {s.get("key") for s in steps if isinstance(s, dict)}
        if missing := sorted(gone - keys):
            raise EditError("invalid_edit", f"no step {missing[0]}")
        steps = [s for s in steps if not (isinstance(s, dict) and s.get("key") in gone)]
        for s in steps:
            if isinstance(s, dict) and isinstance(s.get("depends_on"), list):
                s["depends_on"] = [d for d in s["depends_on"] if d not in gone]
    for s in add:
        if not isinstance(s, dict):
            raise EditError("invalid_edit", "add_steps holds step objects")
        steps.append(copy.deepcopy(s))
    by_key = {s.get("key"): s for s in steps if isinstance(s, dict)}
    for op in sets:
        if not isinstance(op, dict) or set(op) - {"step", "path", "value", "remove"}:
            raise EditError("invalid_edit", "a set operation is {step, path, value | remove}")
        path = op.get("path")
        if not isinstance(path, str) or not path:
            raise EditError("invalid_edit", "path is a dotted string")
        segs = path.split(".")
        if len(segs) > 10 or not all(_SEG.match(s) for s in segs):
            raise EditError("invalid_edit", f"bad path {path[:60]!r}")
        removing = op.get("remove") is True
        if not removing and "value" not in op:
            raise EditError("invalid_edit", "set needs a value (or remove: true)")
        value = copy.deepcopy(op.get("value"))
        key = op.get("step")
        if key is None:
            if segs[0] not in WORKFLOW_EDITABLE:
                raise EditError("invalid_edit", f"{segs[0]} is not editable")
            _set_path(out, segs, value, remove=removing)
            continue
        if key not in by_key:
            raise EditError("invalid_edit", f"no step {str(key)[:40]}")
        if segs[0] not in STEP_EDITABLE:
            raise EditError("invalid_edit", f"step field {segs[0]} is not editable")
        _set_path(by_key[key], segs, value, remove=removing)
    out["steps"] = steps
    return out


__all__ = [
    "BUILDER_CODES",
    "BUILDER_MAX_STEPS",
    "BUILDER_MAX_WALL_SECONDS",
    "DRAFT_WORKFLOW_ID",
    "ComposeResult",
    "EditError",
    "PluginFacts",
    "apply_edit",
    "compose",
    "compose_plan",
    "compose_problems",
    "facts_from_specs",
    "load_plugin_facts",
    "proposal_status",
    "validate_definition",
]
