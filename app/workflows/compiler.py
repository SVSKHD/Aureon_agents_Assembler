"""The workflow v2 compiler: pure validation of a graph definition into an execution plan
(PHASE_3_CONTRACTS.md section 6).

`compile_workflow(raw, plugins, limits)` takes the raw definition, the pinned plugin
versions' registered metadata (fetched by the caller, see `PluginInfo`) and the limits from
settings. It does no I/O, so the same input always gives the same plan and the same
`plan_sha256`.

Rejected before any run exists (each problem has a stable code):

* `invalid_definition` (shape), `duplicate_key`, `self_dependency`, `unknown_dependency`,
  `cycle` (with the offending path, e.g. ``a -> b -> c -> a``);
* `bad_plugin_ref` (not an exact pin), `unknown_plugin_version`, `plugin_not_active`,
  `plugin_not_eligible` (approval-gated or not runnable by the executor),
  `python_only_ai_plugin`;
* `invalid_ref` (malformed), `unknown_ref` (no such step), `forward_ref` (the step is not an
  ancestor: refs only read upstream outputs), `unknown_output_path`, `unknown_input`,
  `missing_input`, `incompatible_schema` (JSON type of the referenced output path vs the
  consumer's input property), `input_conflict`;
* `unbounded_foreach` (no `max_items` or above ORCH_FOREACH_MAX_ITEMS), `invalid_foreach`,
  `step_key_too_long` (a foreach key over MAX_FOREACH_KEY_CHARS, SR-04),
  `too_many_steps` (expanded: a foreach counts `max_items` + 1), `max_parallel_exceeded`;
* condition limits (app/workflows/conditions.py codes) and condition refs that are not
  ancestors / not declared inputs;
* `schema_too_complex`: a pinned schema whose anyOf/oneOf/allOf walk exceeds the node or
  depth bound or refers to itself (SR-02).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from app.plugins.redact import digest
from app.workflows import conditions
from app.workflows.definition import (
    GRAPH_REF_RE,
    ITEM_PATH_RE,
    REF_NAME_RE,
    StepV2,
    WorkflowDefinitionV2,
    canonical_definition,
)

# Foreach children are stored as `<key>[<i>]` in orch.task_steps.step_key (64 chars, SR-04):
# the parent key leaves room for any index up to [9999], whatever ORCH_FOREACH_MAX_ITEMS is.
MAX_FOREACH_KEY_CHARS = 64 - len("[9999]")
EXECUTABLE_LIFECYCLES = frozenset({"active", "deprecated"})
RUNNABLE_MODES = frozenset({"inproc", "sandbox"})
_ANY: None = None  # "type unknown": compatible with everything


@dataclass(frozen=True, slots=True)
class PluginInfo:
    """The registered (immutable) facts of one pinned plugin version."""

    plugin_id: str
    version: str
    checksum: str
    lifecycle: str
    approval_required: bool
    execution_mode: str
    ai_usage: str
    idempotent: bool
    side_effect: str
    timeout_seconds: int
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    closure_checksum: str | None = None
    artifact_sha256: str | None = None  # sandbox bundles: pinned too (start_run re-hashes)

    @property
    def ref(self) -> str:
        return f"{self.plugin_id}@{self.version}"


@dataclass(frozen=True, slots=True)
class CompileLimits:
    max_steps: int = 64  # ORCH_GRAPH_MAX_STEPS (expanded)
    max_parallel: int = 4  # ORCH_GRAPH_MAX_PARALLEL
    foreach_max_items: int = 32  # ORCH_FOREACH_MAX_ITEMS
    max_timeout_seconds: int = 900


@dataclass(frozen=True, slots=True)
class Problem:
    code: str
    message: str
    step: str | None = None


class CompileError(ValueError):
    def __init__(self, problems: list[Problem]) -> None:
        self.problems = problems
        first = problems[0]
        super().__init__(f"{first.code}: {first.message}")
        self.code = first.code
        self.message = first.message
        self.step = first.step

    @property
    def codes(self) -> list[str]:
        return [p.code for p in self.problems]


@dataclass(frozen=True, slots=True)
class CompiledWorkflow:
    definition: WorkflowDefinitionV2
    plan: dict[str, Any]
    plan_sha256: str
    definition_sha256: str


@dataclass
class _Ctx:
    problems: list[Problem] = field(default_factory=list)

    def add(self, code: str, message: str, step: str | None = None) -> None:
        if len(self.problems) < 50:
            self.problems.append(Problem(code, message[:300], step))


# --- JSON Schema helpers (the subset pydantic emits) ------------------------------------------


def _resolve(schema: Any, root: dict[str, Any]) -> Any:
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 16:
        ref = schema["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return {}
        cur: Any = root
        for part in ref[2:].split("/"):
            cur = cur.get(part) if isinstance(cur, dict) else None
        schema = cur if isinstance(cur, dict) else {}
        seen += 1
    return schema


# Bounds of the JSON Schema walk (SR-02): imported plugin schemas are author-controlled, so
# `anyOf`/`oneOf`/`allOf` expansion is deduplicated (each sub-schema is expanded once), capped
# in nodes and depth, and a sub-schema that contains itself through these keywords is refused.
MAX_SCHEMA_NODES = 10_000
MAX_SCHEMA_DEPTH = 32


class SchemaTooComplex(ValueError):
    """A schema the compiler will not expand (cycle, depth or node budget): the compiler
    reports it as `schema_too_complex`."""

    code = "schema_too_complex"


def _branches(schema: Any, root: dict[str, Any]) -> list[dict[str, Any]]:
    """The alternatives a schema admits (anyOf/oneOf flattened, single allOf unwrapped), in
    order, each distinct sub-schema once. Raises SchemaTooComplex past the bounds."""
    out: list[dict[str, Any]] = []
    done: set[int] = set()
    active: set[int] = set()
    budget = MAX_SCHEMA_NODES

    def walk(node: Any, depth: int) -> None:
        nonlocal budget
        budget -= 1
        if budget < 0:
            raise SchemaTooComplex(f"more than {MAX_SCHEMA_NODES} schema nodes")
        if depth > MAX_SCHEMA_DEPTH:
            raise SchemaTooComplex(f"schema nesting deeper than {MAX_SCHEMA_DEPTH}")
        node = _resolve(node, root)
        if not isinstance(node, dict):
            return
        nid = id(node)
        if nid in active:
            raise SchemaTooComplex("a schema refers to itself through anyOf/oneOf/allOf")
        if nid in done:
            return
        subs: list[Any] | None = None
        for key in ("anyOf", "oneOf"):
            if isinstance(node.get(key), list):
                subs = node[key]
                break
        if subs is None and isinstance(node.get("allOf"), list) and len(node["allOf"]) == 1:
            subs = node["allOf"]
        if subs is None:
            out.append(node)
        else:
            active.add(nid)
            for sub in subs:
                walk(sub, depth + 1)
            active.discard(nid)
        done.add(nid)

    walk(schema, 0)
    return out


def _json_type(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def schema_types(schema: Any, root: dict[str, Any]) -> frozenset[str] | None:
    """The JSON types a schema admits; None when unconstrained."""
    types: set[str] = set()
    for b in _branches(schema, root):
        if "const" in b:
            types.add(_json_type(b["const"]))
        elif isinstance(b.get("enum"), list):
            types.update(_json_type(v) for v in b["enum"])
        elif isinstance(b.get("type"), str):
            types.add(b["type"])
        elif isinstance(b.get("type"), list):
            types.update(t for t in b["type"] if isinstance(t, str))
        else:
            return _ANY
    return frozenset(types) if types else _ANY


class _PathMissing(Exception):
    pass


def schema_at(schema: Any, root: dict[str, Any], path: list[str]) -> Any:
    """The sub-schema at `path` (None = unconstrained). Raises _PathMissing."""
    cur: Any = schema
    for seg in path:
        options = [b for b in _branches(cur, root) if b.get("type") != "null"]
        if not options:
            return _ANY
        nxt: Any = _PathMissing
        for b in options:
            t = b.get("type")
            props = b.get("properties")
            if isinstance(props, dict) and seg in props:
                nxt = props[seg]
                break
            if t == "array" or "items" in b:
                if seg.isdigit():
                    nxt = b.get("items", {})
                    break
                continue
            if t in (None, "object"):
                extra = b.get("additionalProperties", None if t is None else True)
                if isinstance(extra, dict):
                    nxt = extra
                    break
                if extra is True or (extra is None and not props):
                    nxt = {}
                    break
        if nxt is _PathMissing:
            raise _PathMissing(seg)
        cur = nxt
    return cur


def compatible(produced: frozenset[str] | None, accepted: frozenset[str] | None) -> bool:
    if produced is None or accepted is None:
        return True
    widen = set(produced)
    if "integer" in widen:
        widen.add("number")
    if "number" in widen:
        widen.add("integer")  # a float-typed value may still be integral at run time
    return bool(widen & accepted)


def _items_schema(schema: Any, root: dict[str, Any]) -> Any:
    for b in _branches(schema, root):
        if b.get("type") == "array" or "items" in b:
            return b.get("items", {})
    return _ANY


# --- the compiler -----------------------------------------------------------------------------


def _parse(raw: Any) -> WorkflowDefinitionV2:
    if isinstance(raw, WorkflowDefinitionV2):
        return raw
    try:
        return WorkflowDefinitionV2.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise CompileError(
            [Problem("invalid_definition", f"{exc.error_count()} problem(s); first at {loc}")]
        ) from None


def _parse_ref(ref: Any) -> tuple[str, str | None] | None:
    if not isinstance(ref, str):
        return None
    m = GRAPH_REF_RE.match(ref)
    return (m.group("key"), m.group("path")) if m else None


def _cycle_path(steps: dict[str, StepV2]) -> list[str] | None:
    """A dependency cycle as a path a -> ... -> a, deterministic (keys in sorted order)."""
    color: dict[str, int] = {}
    stack: list[str] = []

    def dfs(k: str) -> list[str] | None:
        color[k] = 1
        stack.append(k)
        for d in sorted(set(steps[k].depends_on)):
            if d not in steps:
                continue
            if color.get(d) == 1:
                return [*stack[stack.index(d) :], d]
            if color.get(d) is None:
                found = dfs(d)
                if found:
                    return found
        stack.pop()
        color[k] = 2
        return None

    for k in sorted(steps):
        if color.get(k) is None:
            found = dfs(k)
            if found:
                return found
    return None


@dataclass(frozen=True, slots=True)
class _Source:
    """Where one consumer input comes from, for type checks."""

    kind: str  # literal | input | ref | item
    value: Any = None
    refs: tuple[tuple[str, str | None], ...] = ()
    item_path: str | None = None


def _sources(st: StepV2, ctx: _Ctx) -> dict[str, _Source]:
    out: dict[str, _Source] = {}
    for name, ref in st.input_refs.items():
        if not REF_NAME_RE.match(name):
            ctx.add("invalid_definition", f"bad input name {name[:40]!r}", st.key)
            continue
        parsed = _parse_ref(ref)
        if parsed is None:
            ctx.add("invalid_ref", f"input {name}: refs are step:<key>[.path]", st.key)
            continue
        out[name] = _Source("ref", refs=(parsed,))
    for name, value in st.inputs.items():
        if not REF_NAME_RE.match(name):
            ctx.add("invalid_definition", f"bad input name {name[:40]!r}", st.key)
            continue
        if name in out:
            ctx.add("input_conflict", f"input {name} is both a literal and a ref", st.key)
            continue
        if isinstance(value, dict) and len(value) == 1:
            ((marker, arg),) = value.items()
            if marker == "$input":
                out[name] = _Source("input", value=arg)
                continue
            if marker == "$ref":
                parsed = _parse_ref(arg)
                if parsed is None:
                    ctx.add("invalid_ref", f"input {name}: $ref is step:<key>[.path]", st.key)
                    continue
                out[name] = _Source("ref", refs=(parsed,))
                continue
            if marker == "$first":
                refs = [_parse_ref(r) for r in arg] if isinstance(arg, list) else []
                if not refs or len(refs) > 8 or any(r is None for r in refs):
                    ctx.add("invalid_ref", f"input {name}: $first lists 1..8 step refs", st.key)
                    continue
                out[name] = _Source("ref", refs=tuple(r for r in refs if r is not None))
                continue
            if marker == "$item":
                if st.foreach is None:
                    ctx.add("invalid_foreach", f"input {name}: $item outside foreach", st.key)
                    continue
                if not isinstance(arg, str) or not ITEM_PATH_RE.match(arg):
                    ctx.add("invalid_ref", f"input {name}: $item takes a path", st.key)
                    continue
                out[name] = _Source("item", item_path=arg or None)
                continue
        out[name] = _Source("literal", value=value)
    return out


def compile_workflow(
    raw: Any,
    plugins: Mapping[str, PluginInfo],
    limits: CompileLimits | None = None,
) -> CompiledWorkflow:
    """Validate and plan. Raises CompileError with every problem found (up to 50); a schema
    past the walk's bounds (SR-02) is `schema_too_complex`, never a RecursionError."""
    try:
        return _compile_workflow(raw, plugins, limits)
    except (SchemaTooComplex, RecursionError) as exc:
        message = str(exc) if isinstance(exc, SchemaTooComplex) else "schema nesting too deep"
        raise CompileError([Problem("schema_too_complex", message)]) from None


def _compile_workflow(
    raw: Any,
    plugins: Mapping[str, PluginInfo],
    limits: CompileLimits | None,
) -> CompiledWorkflow:
    limits = limits or CompileLimits()
    defn = _parse(raw)
    ctx = _Ctx()

    # --- keys and dependencies ----------------------------------------------------------------
    steps: dict[str, StepV2] = {}
    for st in defn.steps:
        if st.key in steps:
            ctx.add("duplicate_key", f"step key {st.key} appears twice", st.key)
            continue
        steps[st.key] = st
    for st in steps.values():
        if st.foreach is not None and len(st.key) > MAX_FOREACH_KEY_CHARS:
            ctx.add(
                "step_key_too_long",
                f"a foreach step key has at most {MAX_FOREACH_KEY_CHARS} characters "
                "(its iterations are stored as <key>[<i>])",
                st.key,
            )
        if st.key in st.depends_on:
            ctx.add("self_dependency", f"{st.key} depends on itself", st.key)
        if len(set(st.depends_on)) != len(st.depends_on):
            ctx.add("invalid_definition", "depends_on lists a step twice", st.key)
        for d in st.depends_on:
            if d not in steps and d != st.key:
                ctx.add("unknown_dependency", f"{st.key} depends on unknown step {d}", st.key)
    if ctx.problems:
        raise CompileError(ctx.problems)
    cycle = _cycle_path(steps)
    if cycle:
        raise CompileError([Problem("cycle", " -> ".join(cycle), cycle[0])])

    # topological levels and ancestors
    level: dict[str, int] = {}
    ancestors: dict[str, frozenset[str]] = {}
    remaining = dict(steps)
    while remaining:
        ready = sorted(k for k, s in remaining.items() if all(d in level for d in s.depends_on))
        for k in ready:
            s = remaining.pop(k)
            level[k] = 1 + max((level[d] for d in s.depends_on), default=-1)
            anc: set[str] = set()
            for d in s.depends_on:
                anc.add(d)
                anc |= ancestors[d]
            ancestors[k] = frozenset(anc)
    levels: list[list[str]] = [[] for _ in range(max(level.values()) + 1)]
    for k in sorted(level):
        levels[level[k]].append(k)

    # --- plugins ------------------------------------------------------------------------------
    infos: dict[str, PluginInfo] = {}
    for st in steps.values():
        pid, sep, version = st.plugin.partition("@")
        from app.plugins.contract import SEMVER_RE  # pure module

        if not sep or not pid or not SEMVER_RE.match(version):
            ctx.add("bad_plugin_ref", f"{st.plugin[:60]} is not an exact id@x.y.z pin", st.key)
            continue
        info = plugins.get(st.plugin)
        if info is None:
            ctx.add("unknown_plugin_version", f"{st.plugin} is not registered", st.key)
            continue
        if info.lifecycle not in EXECUTABLE_LIFECYCLES:
            ctx.add("plugin_not_active", f"{st.plugin} is {info.lifecycle}", st.key)
            continue
        if info.approval_required:
            ctx.add("plugin_not_eligible", f"{st.plugin}: approval_required", st.key)
            continue
        if info.execution_mode not in RUNNABLE_MODES:
            ctx.add("plugin_not_eligible", f"{st.plugin}: {info.execution_mode} mode", st.key)
            continue
        if defn.python_only and info.ai_usage != "none":
            ctx.add("python_only_ai_plugin", f"{st.plugin} uses AI ({info.ai_usage})", st.key)
            continue
        infos[st.key] = info

    # --- limits -------------------------------------------------------------------------------
    if defn.max_parallel is not None and defn.max_parallel > limits.max_parallel:
        ctx.add(
            "max_parallel_exceeded", f"max_parallel {defn.max_parallel} > {limits.max_parallel}"
        )
    expanded = 0
    for st in steps.values():
        expanded += 1
        if st.foreach is not None:
            mi = st.foreach.max_items
            if mi is None or mi > limits.foreach_max_items:
                ctx.add(
                    "unbounded_foreach",
                    f"foreach needs max_items <= {limits.foreach_max_items}",
                    st.key,
                )
                continue
            expanded += mi
    if expanded > limits.max_steps:
        ctx.add("too_many_steps", f"{expanded} steps after expansion > {limits.max_steps}")
    if defn.budget.max_steps is not None and defn.budget.max_steps < 1:
        ctx.add("invalid_definition", "budget.max_steps must be >= 1")

    # --- inputs, refs and schemas --------------------------------------------------------------
    run_inputs = defn.inputs

    def output_schema_of(key: str, path: str | None, where: str, consumer: str) -> Any:
        """Schema of `step:key.path` as a consumer sees it (foreach steps yield arrays)."""
        info = infos.get(key)
        if info is None:
            return _ANY
        root = info.output_schema
        try:
            sub = schema_at(root, root, path.split(".") if path else [])
        except _PathMissing as exc:
            ctx.add(
                "unknown_output_path",
                f"{where}: {key} has no output path {path} (at {str(exc)[:40]})",
                consumer,
            )
            return _PathMissing
        if steps[key].foreach is not None:
            return {"type": "array", "_items": sub}
        return sub

    def types_of(sub: Any, key: str) -> frozenset[str] | None:
        if sub is _ANY or sub is _PathMissing:
            return _ANY
        if isinstance(sub, dict) and "_items" in sub:
            return frozenset({"array"})
        info = infos.get(key)
        return schema_types(sub, info.output_schema) if info else _ANY

    def check_ref(key: str, path: str | None, consumer: str, where: str) -> Any:
        if key not in steps:
            ctx.add("unknown_ref", f"{where}: no step {key}", consumer)
            return _PathMissing
        if key not in ancestors[consumer]:
            ctx.add("forward_ref", f"{where}: {key} is not an ancestor of {consumer}", consumer)
            return _PathMissing
        return output_schema_of(key, path, where, consumer)

    for st in steps.values():
        info = infos.get(st.key)
        srcs = _sources(st, ctx)
        in_root = info.input_schema if info else {}
        in_props: dict[str, Any] = {}
        closed = False
        required: list[str] = []
        if info is not None:
            top = _resolve(in_root, in_root)
            in_props = dict(top.get("properties") or {})
            closed = top.get("additionalProperties") is False
            required = list(top.get("required") or [])
        item_schema: Any = _ANY
        item_root: dict[str, Any] = {}
        if st.foreach is not None:
            parsed = _parse_ref(st.foreach.items)
            if parsed is None:
                ctx.add("invalid_foreach", "foreach.items is step:<key>[.path]", st.key)
            else:
                sub = check_ref(parsed[0], parsed[1], st.key, "foreach.items")
                if sub is not _PathMissing:
                    t = types_of(sub, parsed[0])
                    if not compatible(t, frozenset({"array"})):
                        ctx.add(
                            "incompatible_schema",
                            f"foreach.items {st.foreach.items} is not an array",
                            st.key,
                        )
                    src_info = infos.get(parsed[0])
                    if src_info is not None and isinstance(sub, dict):
                        item_root = src_info.output_schema
                        item_schema = (
                            sub["_items"] if "_items" in sub else _items_schema(sub, item_root)
                        )
        for name, src in srcs.items():
            where = f"input {name}"
            if info is not None and closed and name not in in_props:
                ctx.add("unknown_input", f"{st.plugin} has no input {name}", st.key)
                continue
            accepted = (
                schema_types(in_props[name], in_root)
                if info is not None and name in in_props
                else _ANY
            )
            if src.kind == "literal":
                if not compatible(frozenset({_json_type(src.value)}), accepted):
                    ctx.add("incompatible_schema", f"{where}: literal type mismatch", st.key)
            elif src.kind == "input":
                spec = run_inputs.get(src.value) if isinstance(src.value, str) else None
                if spec is None:
                    ctx.add("unknown_input", f"{where}: run input {src.value!r} undeclared", st.key)
                elif not compatible(frozenset({spec.type}), accepted):
                    ctx.add("incompatible_schema", f"{where}: run input type mismatch", st.key)
            elif src.kind == "ref":
                for key, path in src.refs:
                    sub = check_ref(key, path, st.key, where)
                    if sub is _PathMissing:
                        continue
                    if not compatible(types_of(sub, key), accepted):
                        ctx.add(
                            "incompatible_schema",
                            f"{where}: step:{key}{'.' + path if path else ''} "
                            f"({sorted(types_of(sub, key) or [])}) vs {sorted(accepted or [])}",
                            st.key,
                        )
            elif src.kind == "item":
                sub = item_schema
                if src.item_path and sub is not _ANY:
                    try:
                        sub = schema_at(sub, item_root, src.item_path.split("."))
                    except _PathMissing:
                        ctx.add(
                            "unknown_output_path", f"{where}: item has no {src.item_path}", st.key
                        )
                        continue
                t = schema_types(sub, item_root) if sub is not _ANY else _ANY
                if not compatible(t, accepted):
                    ctx.add("incompatible_schema", f"{where}: item type mismatch", st.key)
        if info is not None:
            for name in required:
                if name not in srcs:
                    ctx.add("missing_input", f"{st.plugin} requires input {name}", st.key)
        # condition
        if st.when is not None:
            probs, refs = conditions.validate(st.when)
            for p in probs:
                ctx.add(p.code, f"when: {p.message}", st.key)
            for key, path in refs.steps:
                sub = check_ref(key, path, st.key, "when")
                del sub
            for name in refs.inputs:
                if name not in run_inputs:
                    ctx.add("unknown_input", f"when: run input {name!r} undeclared", st.key)

    if ctx.problems:
        raise CompileError(ctx.problems)

    # --- plan ---------------------------------------------------------------------------------
    edges = sorted({(d, k) for k, s in steps.items() for d in s.depends_on})
    max_parallel = min(defn.max_parallel or limits.max_parallel, limits.max_parallel)
    plan_steps = []
    for k in sorted(steps, key=lambda x: (level[x], x)):
        st, info = steps[k], infos[k]
        plan_steps.append(
            {
                "key": k,
                "level": level[k],
                "plugin": st.plugin,
                "plugin_checksum": info.checksum,
                "depends_on": sorted(st.depends_on),
                "trigger_rule": st.trigger_rule,
                "on_failure": st.on_failure,
                "has_condition": st.when is not None,
                "foreach": (
                    {"items": st.foreach.items, "max_items": st.foreach.max_items}
                    if st.foreach
                    else None
                ),
                "retry": st.retry.model_dump(mode="json"),
                "timeout_seconds": min(
                    st.timeout_seconds or info.timeout_seconds,
                    info.timeout_seconds,
                    limits.max_timeout_seconds,
                ),
                "idempotent": info.idempotent,
                "side_effect": info.side_effect,
            }
        )
    definition_sha = digest(canonical_definition(defn))
    plan: dict[str, Any] = {
        "schema_version": 2,
        "workflow_id": defn.id,
        "definition_sha256": definition_sha,
        "python_only": defn.python_only,
        "max_parallel": max_parallel,
        "budget": defn.budget.model_dump(mode="json", exclude_none=True),
        "levels": levels,
        "edges": [{"from": a, "to": b} for a, b in edges],
        "steps": plan_steps,
        "plugins": {info.ref: _pin(info) for info in sorted(infos.values(), key=lambda i: i.ref)},
        "max_expanded_steps": expanded,
    }
    return CompiledWorkflow(defn, plan, digest(plan), definition_sha)


def _pin(info: PluginInfo) -> dict[str, Any]:
    """What the plan pins per plugin version. `artifact_sha256` only for bundles, so plans of
    built-in-only workflows keep their Phase 3 shape (and sha256)."""
    pin: dict[str, Any] = {"checksum": info.checksum, "closure_checksum": info.closure_checksum}
    if info.artifact_sha256:
        pin["artifact_sha256"] = info.artifact_sha256
    return pin


def plugin_refs(raw: Any) -> list[str]:
    """The plugin refs a (raw) v2 definition pins, for the caller's registry lookup."""
    steps = raw.get("steps") if isinstance(raw, dict) else None
    if isinstance(raw, WorkflowDefinitionV2):
        return sorted({s.plugin for s in raw.steps})
    if not isinstance(steps, list):
        return []
    return sorted(
        {s["plugin"] for s in steps if isinstance(s, dict) and isinstance(s.get("plugin"), str)}
    )


__all__ = [
    "MAX_FOREACH_KEY_CHARS",
    "CompileError",
    "CompileLimits",
    "CompiledWorkflow",
    "PluginInfo",
    "Problem",
    "SchemaTooComplex",
    "compatible",
    "compile_workflow",
    "plugin_refs",
    "schema_at",
    "schema_types",
]
