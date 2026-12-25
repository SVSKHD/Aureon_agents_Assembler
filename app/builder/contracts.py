"""Shared Phase 4 contracts: every workstream reads and writes these shapes.

Pure data (pydantic, no I/O). The API schemas in app/schemas/builder.py wrap them; the
database stores them as JSONB (app/models/builder.py). Change a field here only with every
workstream's owner: these are the integration seams.

Values that cannot be measured are None and are shown as "unknown", never 0.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RESOLVER_VERSION = "1"
STATIC_VALIDATION_VERSION = "1"
GENERATOR_VERSION = "1"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- requirements


class AiMode(StrEnum):
    """Per-request choice. `off`: no model call, whatever settings allow."""

    off = "off"
    allowed = "allowed"


class Outcome(StrEnum):
    """What the deterministic resolver concluded (Workstream A)."""

    reuse_workflow = "reuse_workflow"  # an approved workflow fits and every input is known
    needs_parameters = "needs_parameters"  # a workflow fits; required inputs are missing
    compose = "compose"  # active plugins cover every need; a deterministic proposal is possible
    ambiguous = "ambiguous"  # several readings tie; the user (or AI, if allowed) must choose
    needs_ai_design = "needs_ai_design"  # novel structure; AI design needed (and allowed)
    capability_gap = "capability_gap"  # at least one need has no active plugin


class AiReason(StrEnum):
    """Why AI would be needed. Empty list = AI is not needed."""

    no_known_pattern = "no_known_pattern"  # nothing in the vocabulary matched the text
    ambiguous_requirement = "ambiguous_requirement"
    novel_composition = "novel_composition"  # needs exist but no deterministic recipe wires them
    missing_capability = "missing_capability"  # a plugin must be generated


class AiBlock(StrEnum):
    """Why AI is needed but will not be used. None = not blocked."""

    request_ai_off = "request_ai_off"
    builder_ai_disabled = "builder_ai_disabled"
    ai_paused = "ai_paused"
    ai_not_configured = "ai_not_configured"
    budget_exhausted = "budget_exhausted"
    daily_limit = "daily_limit"


class AiDecision(_Strict):
    needed: bool
    reasons: list[AiReason] = Field(default_factory=list)
    allowed: bool  # needed and nothing blocks it
    blocked_by: AiBlock | None = None
    explanation: str = ""


class ParamValue(_Strict):
    name: str
    value: Any = None
    source: Literal["structured", "text", "default"]
    # The text span the value came from (start, end), when source == "text".
    span: tuple[int, int] | None = None


class ParamNeed(_Strict):
    name: str
    type: str  # JSON type
    required: bool
    description: str = ""


class WorkflowMatch(_Strict):
    workflow_id: str
    version: int
    title: str
    score: float = Field(ge=0, le=1)
    via: Literal["mapping", "pattern", "catalogue"]
    pattern_id: str | None = None
    inputs: list[ParamNeed] = Field(default_factory=list)
    missing_inputs: list[str] = Field(default_factory=list)
    run_inputs: dict[str, Any] = Field(default_factory=dict)  # proposed, from known params
    python_only: bool
    plugins: list[str] = Field(default_factory=list)  # pins id@ver


class PluginMatch(_Strict):
    ref: str  # id@ver
    plugin_id: str
    version: str
    name: str
    capabilities: list[str]
    matched: list[str]  # capability tags this need matched
    exact: bool
    score: float = Field(ge=0, le=1)
    lifecycle: str
    execution_mode: str
    side_effect: str
    permissions: list[str] = Field(default_factory=list)
    ai_usage: str = "none"


class CapabilityNeed(_Strict):
    capability: str  # vocabulary tag, e.g. table.parse.csv
    terms: list[str]  # words of the requirement that produced it
    status: Literal["available", "missing", "blocked"]
    plugins: list[PluginMatch] = Field(default_factory=list)
    note: str = ""


class CapabilityGap(_Strict):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    capability: str
    title: str
    description: str
    terms: list[str] = Field(default_factory=list)
    # Why no existing plugin (or composition) covers it.
    reason: str
    # Where it would sit: what it consumes and produces (JSON-schema hints, not code).
    input_hint: dict[str, Any] = Field(default_factory=dict)
    output_hint: dict[str, Any] = Field(default_factory=dict)
    # Deliberately out of scope for generation (e.g. trade execution, Phase 7 backtesting).
    generation_allowed: bool = True
    refusal: str | None = None


class Ambiguity(_Strict):
    kind: Literal["workflow", "capability", "parameter"]
    message: str
    options: list[str]


class Resolution(_Strict):
    resolver_version: str = RESOLVER_VERSION
    requirement_key: str  # sha256 of the normalised requirement (reuse and mapping key)
    outcome: Outcome
    workflows: list[WorkflowMatch] = Field(default_factory=list)
    needs: list[CapabilityNeed] = Field(default_factory=list)
    gaps: list[CapabilityGap] = Field(default_factory=list)
    params: list[ParamValue] = Field(default_factory=list)
    missing_params: list[ParamNeed] = Field(default_factory=list)
    ambiguities: list[Ambiguity] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)  # union over the chosen plugins
    unmatched_terms: list[str] = Field(default_factory=list)
    ai: AiDecision
    explanation: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- workflow proposals


class ProposalOrigin(StrEnum):
    reuse = "reuse"  # an existing workflow version, unchanged
    compose = "compose"  # deterministic recipe (no AI)
    ai = "ai"  # AI-designed definition, validated deterministically
    edit = "edit"  # a user revision of an earlier proposal


class ProposalStatus(StrEnum):
    invalid = "invalid"  # does not compile; problems listed
    valid = "valid"  # compiles; can be submitted
    blocked = "blocked"  # compiles only once a missing/draft capability is active
    submitted = "submitted"  # approval requested (audit.approval_requests)
    published = "published"  # approved and saved as an immutable workflow version
    rejected = "rejected"  # approval denied or expired
    invalidated = "invalidated"  # approval invalidated (content or pins drifted)
    superseded = "superseded"  # a later revision replaced it


class CompileProblem(_Strict):
    code: str
    message: str
    step: str | None = None


class CompileReport(_Strict):
    ok: bool
    problems: list[CompileProblem] = Field(default_factory=list)
    definition_sha256: str | None = None
    plan_sha256: str | None = None
    levels: list[list[str]] = Field(default_factory=list)
    plugins: list[str] = Field(default_factory=list)  # pins
    permissions: list[str] = Field(default_factory=list)
    side_effects: dict[str, str] = Field(default_factory=dict)  # step -> side effect
    python_only: bool | None = None
    # Steps whose plugin is a generated draft (blocked until sandbox validation + approval).
    blocked_steps: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- plugin generation


class LimitsSpec(_Strict):
    timeout_seconds: int = Field(default=30, ge=1, le=120)
    memory_mb: int = Field(default=128, ge=32, le=512)
    cpu_seconds: int = Field(default=10, ge=1, le=60)
    max_input_bytes: int = Field(default=1_000_000, ge=1024, le=5_000_000)
    max_output_bytes: int = Field(default=1_000_000, ge=1024, le=2_000_000)


class ExampleCase(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    input: dict[str, Any]
    config: dict[str, Any] = Field(default_factory=dict)
    expect: dict[str, Any] | None = None  # the exact output (sandbox tests compare ==)
    expect_error: str | None = None  # error code for a negative case


class CapabilitySpec(_Strict):
    """What a missing plugin must do, defined BEFORE any generation (Workstream C, steps 1-8).

    Built deterministically from a CapabilityGap and the user's edits; AI only writes code
    that satisfies it. Permissions are always empty: generated plugins get no network,
    no filesystem beyond nothing, no secrets, no side effects.
    """

    gap_key: str
    plugin_id: str  # <namespace>.<slug>, e.g. gen.text_sentiment
    version: str = "0.1.0"
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=600)
    category: str
    capabilities: list[str] = Field(min_length=1, max_length=8)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    config_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False}
    )
    permissions: list[str] = Field(default_factory=list, max_length=0)
    side_effect: Literal["none"] = "none"
    network: Literal["none"] = "none"
    filesystem: Literal["none"] = "none"
    limits: LimitsSpec = Field(default_factory=LimitsSpec)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=20)
    examples: list[ExampleCase] = Field(min_length=1, max_length=20)
    # Step 1-2 evidence: what was searched and why nothing (or no composition) covers it.
    searched: list[str] = Field(default_factory=list)
    composition_considered: str = ""
    rationale: str = Field(min_length=1)


class PluginStage(StrEnum):
    """Logical stages of a generated capability (Workstream E). Stages after
    `draft_registered` follow the registry lifecycle of the imported draft version."""

    spec_ready = "spec_ready"
    generation_failed = "generation_failed"
    generated = "generated"
    static_failed = "static_failed"
    static_passed = "static_passed"
    draft_registered = "draft_registered"  # plugins.plugin_versions row, lifecycle draft
    sandbox_validation_pending = "sandbox_validation_pending"  # blocked: no approved isolation
    sandbox_validation_passed = "sandbox_validation_passed"  # registry lifecycle validated
    approval_pending = "approval_pending"  # plugin.version approval requested
    approved = "approved"
    active = "active"
    rejected = "rejected"
    superseded = "superseded"
    disabled = "disabled"
    deprecated = "deprecated"
    revoked = "revoked"


class Provenance(_Strict):
    generator_version: str = GENERATOR_VERSION
    requirement_id: str
    plugin_proposal_id: str
    spec_sha256: str
    prompt_sha256: str | None = None
    provider: str | None = None
    model_requested: str | None = None
    model_actual: str | None = None
    usage_ids: list[int] = Field(default_factory=list)
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: str | None = None  # decimal as text; None = unknown
    attempts: int = 0
    generated_at: str | None = None  # ISO 8601


class PluginPackage(_Strict):
    """A generated package as stored (never imported or executed by the API or workers)."""

    files: dict[str, str]  # path -> text: plugin.py, tests/test_plugin.py, README.md, ...
    manifest: dict[str, Any]  # server-built app.plugins.validation.Manifest fields
    lockfile: str = ""  # generated plugins declare no third-party dependencies
    provenance: Provenance
    bundle_sha256: str  # sha256 of app.plugins.validation.build_bundle(...).to_bytes()
    bundle_bytes: int


class CheckStatus(StrEnum):
    passed = "pass"
    failed = "fail"
    blocked = "blocked"  # could not run here (e.g. executable tests without the sandbox)


class StaticProblem(_Strict):
    code: str
    message: str
    path: str | None = None
    line: int | None = None


class StaticCheck(_Strict):
    name: str
    status: CheckStatus
    problems: list[StaticProblem] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)


class StaticReport(_Strict):
    version: str = STATIC_VALIDATION_VERSION
    bundle_sha256: str
    checks: list[StaticCheck]
    # True only when every check that ran passed. Blocked checks do not pass anything.
    passed: bool
    executable_tests: Literal["blocked", "not_required"] = "blocked"
    executable_tests_reason: str = "sandbox_unavailable"
    digest: str  # sha256 of the report without this field


# Static validation check names, in order (Workstream D).
STATIC_CHECKS = (
    "manifest",
    "syntax",
    "ast_policy",
    "imports",
    "dependencies",
    "schemas",
    "secrets",
    "permissions",
    "resources",
    "integrity",
    "tests_spec",
    "workflow_compile",
)
