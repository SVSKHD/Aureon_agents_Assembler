"""The central agent registry: manifests, adapters and health (Phase 3, docs/42-agent-registry.md).

Every agent is described by one `Manifest`: identity, version, capabilities, supported actions,
the permissions a caller needs, how to reach it, how it authenticates, its execution constraints
and its health. Four adapter kinds reach an agent:

- `rest`: an independently deployed HTTP service. Health = GET `health_path`.
- `internal`: a process inside this deployment that heartbeats into `agents.agents`
  (app/agents/registry.py). Health = its heartbeat state, aggregated over `internal_ids`.
- `websocket` and `mcp`: declared, with no health probe yet. They report `unknown`, never healthy.

Built-in manifests cover the agents named in the brief. An agent that is not implemented in this
repository is declared with `enabled: false` and reports `not_registered`. External agents come
from ORCH_EXTERNAL_AGENTS, validated at startup; a bad entry stops the API from starting.
Manifests never hold credentials: `extra="forbid"` rejects any secret-shaped field.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.core.logging import get_logger
from app.models.places import ACTIONS as PLACES_ACTIONS
from app.orchestrator.scopes import AUDIENCES, SCOPES

log = get_logger(__name__)

AdapterKind = Literal["rest", "websocket", "mcp", "internal"]
AuthMethod = Literal["aureon_token", "none", "internal"]
Role = Literal["user", "admin"]

HEALTH_STATUSES: tuple[str, ...] = (
    "healthy",
    "paused",
    "degraded",
    "stale",
    "unreachable",
    "not_registered",
    "unknown",
)
# Worst last. An aggregate over several internal agents reports the worst member.
_RANK = {status: i for i, status in enumerate(HEALTH_STATUSES)}
_SLUG = r"^[a-z][a-z0-9-]{1,47}$"
_NAME = r"^[a-z][a-z0-9_.:-]{0,63}$"
_VERSION = r"^\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?$"


class Constraints(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_concurrency: int = Field(default=1, ge=1, le=64)
    timeout_seconds: float = Field(default=10.0, gt=0, le=600)
    requires_approval: bool = False
    streaming: bool = False


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=_SLUG)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=500)
    version: str = Field(pattern=_VERSION)
    capabilities: tuple[str, ...] = Field(default=(), max_length=64)
    actions: tuple[str, ...] = Field(default=(), max_length=64)
    required_scopes: tuple[str, ...] = Field(default=(), max_length=16)
    required_role: Role = "admin"
    adapter: AdapterKind
    endpoint: str = ""
    internal_ids: tuple[str, ...] = Field(default=(), max_length=32)
    health_path: str = Field(default="/v1/health", pattern=r"^/[A-Za-z0-9_/.-]{0,120}$")
    auth: AuthMethod = "internal"
    audience: str | None = None
    constraints: Constraints = Field(default_factory=Constraints)
    enabled: bool = True
    builtin: bool = False

    @field_validator("capabilities", "actions")
    @classmethod
    def _names(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for v in values:
            if not re.fullmatch(_NAME, v):
                raise ValueError(f"invalid name {v!r}: lowercase letters, digits and . _ : -")
        return values

    @field_validator("internal_ids")
    @classmethod
    def _internal_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for v in values:
            if not re.fullmatch(_SLUG, v):
                raise ValueError(f"invalid internal agent id {v!r}")
        return values

    @model_validator(mode="after")
    def _consistent(self) -> Manifest:
        unknown = set(self.required_scopes) - SCOPES.keys()
        if unknown:
            raise ValueError(f"unknown scopes: {sorted(unknown)}")
        if self.auth == "aureon_token":
            if self.audience not in AUDIENCES:
                raise ValueError("auth aureon_token needs an audience Aureon issues tokens for")
        elif self.audience is not None:
            raise ValueError("audience is only valid with auth aureon_token")
        if self.adapter == "internal":
            if not self.internal_ids:
                raise ValueError("an internal agent needs internal_ids")
            if self.endpoint:
                raise ValueError("an internal agent has no endpoint; use internal_ids")
        elif self.enabled:
            _check_endpoint(self.adapter, self.endpoint)
        return self


def _check_endpoint(adapter: AdapterKind, endpoint: str) -> None:
    parts = urlsplit(endpoint)
    schemes = {"rest": {"http", "https"}, "mcp": {"http", "https"}, "websocket": {"ws", "wss"}}
    if adapter not in schemes or parts.scheme not in schemes[adapter] or not parts.hostname:
        raise ValueError(f"{adapter} endpoint must be a {'/'.join(sorted(schemes[adapter]))} URL")
    if parts.username or parts.password:
        raise ValueError("endpoint must not carry credentials")
    if parts.query or parts.fragment:
        raise ValueError("endpoint must not carry a query or fragment")


# --- built-in manifests ----------------------------------------------------------------------


def builtin_manifests(freefall_base_url: str = "") -> list[Manifest]:
    """The agents the brief names. Unimplemented ones are declared disabled, never faked."""
    freefall_on = bool(freefall_base_url)
    return [
        Manifest(
            id="freefall",
            name="Freefall Computer Control",
            description="Authorized remote control of a paired computer, run by the independent "
            "Freefall service (docs/43).",
            version="0.0.0",
            capabilities=("device.pair", "device.session", "screen.observe", "task.background"),
            actions=(
                "health",
                "capabilities",
                "devices.list",
                "devices.approve",
                "devices.revoke",
                "sessions.create",
                "sessions.get",
                "sessions.authorize",
                "sessions.stop",
                "tasks.submit",
                "tasks.get",
                "tasks.cancel",
                "tasks.events",
                "emergency_stop",
            ),
            required_scopes=("freefall:read",),
            required_role="admin",
            adapter="rest",
            endpoint=freefall_base_url,
            health_path="/v1/health",
            auth="aureon_token",
            audience="freefall",
            constraints=Constraints(
                max_concurrency=1, timeout_seconds=15, requires_approval=True, streaming=True
            ),
            enabled=freefall_on,
            builtin=True,
        ),
        _internal(
            "coding",
            "Coding Agent",
            "Reads allowlisted repositories and makes reviewed changes in isolated worktrees.",
            ("coding",),
            ("analyze", "change", "git.clone", "git.pull", "git.push"),
            requires_approval=True,
        ),
        _internal(
            "imaging",
            "Imaging Agent",
            "Generates images with the local Stable Diffusion worker.",
            ("imaging",),
            ("image.generate",),
        ),
        _internal(
            "trading",
            "Trading Agent",
            "Read-only broker feeds, paper trading and the MT5 bot. Orders stay behind approvals.",
            ("dhan-feed", "mt5-bot"),
            ("feed.status", "positions.read", "paper.simulate"),
            requires_approval=True,
        ),
        _internal(
            "research",
            "Research Agent",
            "Market data, signals, screening, backtests and Claude explanations.",
            (
                "market-data",
                "technical-analysis",
                "signal",
                "risk",
                "backtest",
                "ai-research",
                "screener",
                "candle-backfill",
            ),
            ("screen", "backtest", "explain"),
            role="user",
        ),
        _internal(
            "claude",
            "Claude Gateway (reasoning layer)",
            "The only AI provider: routing, redaction, budgets and usage for every agent call.",
            ("claude",),
            ("complete", "usage.read"),
        ),
        _internal(
            "fitness",
            "Fitness Agent",
            "Optional workout helpers on Claude: program drafts, session and weekly reviews, "
            "substitutions, progression and voice fallback. Off until enabled, consented and "
            "switched on per workflow; results are proposals (docs/49).",
            ("fitness",),
            (
                "fitness.program_builder",
                "fitness.session_review",
                "fitness.weekly_review",
                "fitness.substitution",
                "fitness.progression",
                "fitness.voice_interpret",
            ),
            role="user",
        ),
        _internal(
            "places",
            "Trip Assistant",
            "Places to Visit: optional trip suggestions on Claude over provider-verified "
            "candidates (Google Places or OpenStreetMap), plus Python-only route order and "
            "conflict checks. Off until enabled, consented and switched on per action; "
            "suggestions are applied only when accepted (docs/50).",
            ("places",),
            tuple(f"places.{a}" for a in PLACES_ACTIONS),
            role="user",
        ),
        _not_implemented(
            "opengym-mcp",
            "openGym MCP",
            "Interoperability with openGym over MCP (Aureon has no MCP client yet; docs/49).",
        ),
        _not_implemented(
            "voice-studio",
            "Voice Studio",
            "Speech-to-text, text-to-speech and voice profiles (docs/44 interfaces only).",
        ),
        _not_implemented(
            "sound-studio",
            "Sound Studio",
            "Licensed music, sound effects and FFmpeg mixing for Reels (docs/44 interfaces only).",
        ),
        _not_implemented("email", "Email Agent", "Reads and drafts email for the signed-in user."),
        _not_implemented("calendar", "Calendar Agent", "Reads and writes calendar appointments."),
        _not_implemented("browser", "Browser Agent", "Drives a browser for supervised tasks."),
        _not_implemented("social-media", "Social Media Agent", "Drafts and schedules posts."),
        _not_implemented(
            "aquakart",
            "Aquakart Agent",
            "Aquakart blogs, catalogue and social drafts. Not part of this repository yet.",
        ),
    ]


def _internal(
    id_: str,
    name: str,
    description: str,
    internal_ids: tuple[str, ...],
    actions: tuple[str, ...],
    *,
    requires_approval: bool = False,
    role: Role = "admin",
) -> Manifest:
    return Manifest(
        id=id_,
        name=name,
        description=description,
        version="1.0.0",
        capabilities=actions,
        actions=actions,
        required_role=role,
        adapter="internal",
        internal_ids=internal_ids,
        auth="internal",
        constraints=Constraints(
            max_concurrency=1, timeout_seconds=60, requires_approval=requires_approval
        ),
        builtin=True,
    )


def _not_implemented(id_: str, name: str, description: str) -> Manifest:
    return Manifest(
        id=id_,
        name=name,
        description=f"{description} Not implemented in this repository yet.",
        version="0.0.0",
        adapter="rest",
        endpoint="",
        enabled=False,
        builtin=True,
    )


def parse_external(raw: Iterable[dict[str, Any]], taken: set[str]) -> list[Manifest]:
    """Validate ORCH_EXTERNAL_AGENTS entries. Any error raises, so bad config stops startup."""
    manifests: list[Manifest] = []
    for entry in raw:
        if entry.get("builtin"):
            raise ValueError("external agents cannot claim builtin=true")
        try:
            manifest = Manifest.model_validate(entry)
        except ValidationError as exc:
            reason = exc.errors()[0]["msg"]
            raise ValueError(f"invalid external agent {entry.get('id')!r}: {reason}") from exc
        if manifest.id in taken:
            raise ValueError(f"duplicate agent id {manifest.id!r}")
        taken.add(manifest.id)
        manifests.append(manifest)
    return manifests


# --- health ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Probe:
    status: str
    latency_ms: int | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class HealthReport:
    agent_id: str
    status: str
    checked_at: datetime
    latency_ms: int | None
    detail: str | None
    members: tuple[tuple[str, str], ...] = ()


InternalState = Callable[[str], Awaitable[str | None]]


def internal_status(state: str | None) -> str:
    """Map an `agents.agents` effective state (app/agents/registry.py) to a health status."""
    if state is None:
        return "not_registered"
    if state in ("idle", "busy"):
        return "healthy"
    if state == "paused":
        return "paused"
    if state == "stale":
        return "stale"
    if state == "error":
        return "degraded"
    if state == "stopped":
        return "unreachable"
    return "unknown"


class RestAdapter:
    """GET {endpoint}{health_path}. 2xx = healthy; other codes = degraded; no answer = unreachable.

    Errors never include the URL, which is configuration and may carry a host you prefer not to
    show in a UI; only the exception class name is reported."""

    def __init__(self, http: httpx.AsyncClient, manifest: Manifest) -> None:
        self.http = http
        self.manifest = manifest

    async def probe(self) -> Probe:
        url = self.manifest.endpoint.rstrip("/") + self.manifest.health_path
        started = time.perf_counter()
        try:
            response = await self.http.get(url, timeout=self.manifest.constraints.timeout_seconds)
        except httpx.HTTPError as exc:
            return Probe("unreachable", None, type(exc).__name__)
        latency = int((time.perf_counter() - started) * 1000)
        if 200 <= response.status_code < 300:
            return Probe("healthy", latency)
        return Probe("degraded", latency, f"http {response.status_code}")


class CentralRegistry:
    def __init__(
        self,
        manifests: Sequence[Manifest],
        *,
        http: httpx.AsyncClient,
        internal_state: InternalState,
        cache_seconds: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        ids = [m.id for m in manifests]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate agent ids in the registry")
        self._manifests = {m.id: m for m in manifests}
        self._http = http
        self._internal_state = internal_state
        self._cache_seconds = cache_seconds
        self._clock = clock
        self._cache: dict[str, tuple[float, HealthReport]] = {}

    def list(self) -> list[Manifest]:
        return list(self._manifests.values())

    def get(self, agent_id: str) -> Manifest | None:
        return self._manifests.get(agent_id)

    async def health(self, agent_id: str, *, fresh: bool = False) -> HealthReport:
        manifest = self._manifests[agent_id]
        now = self._clock()
        cached = self._cache.get(agent_id)
        if not fresh and cached is not None and now - cached[0] < self._cache_seconds:
            return cached[1]
        report = await self._compute(manifest)
        self._cache[agent_id] = (now, report)
        return report

    async def _compute(self, m: Manifest) -> HealthReport:
        checked = datetime.now(UTC)
        if not m.enabled:
            return HealthReport(m.id, "not_registered", checked, None, "not enabled")
        if m.adapter == "rest":
            probe = await RestAdapter(self._http, m).probe()
            return HealthReport(m.id, probe.status, checked, probe.latency_ms, probe.detail)
        if m.adapter == "internal":
            members: list[tuple[str, str]] = []
            for member in m.internal_ids:
                members.append((member, internal_status(await self._safe_state(member))))
            worst = max((s for _, s in members), key=lambda s: _RANK[s])
            return HealthReport(m.id, worst, checked, None, None, tuple(members))
        return HealthReport(m.id, "unknown", checked, None, f"{m.adapter} has no health probe yet")

    async def _safe_state(self, member: str) -> str | None:
        try:
            return await self._internal_state(member)
        except Exception as exc:  # a DB outage must not take the whole listing down
            log.warning("agent_state_unavailable", agent=member, error=type(exc).__name__)
            return "unknown"


def build_registry(
    settings: Any,
    *,
    http: httpx.AsyncClient,
    internal_state: InternalState,
) -> CentralRegistry:
    """Built-in agents plus ORCH_EXTERNAL_AGENTS, validated. Raises ValueError on bad config."""
    builtins = builtin_manifests(settings.FREEFALL_BASE_URL)
    taken = {m.id for m in builtins}
    externals = parse_external(settings.ORCH_EXTERNAL_AGENTS, taken)
    return CentralRegistry(builtins + externals, http=http, internal_state=internal_state)


def db_internal_state(sessionmaker: Any, stale_after: float) -> InternalState:
    """Effective state of an internal agent from `agents.agents` (the same rule the API uses)."""
    from app.agents.registry import effective_state
    from app.models.agents import Agent

    async def state(agent_id: str) -> str | None:
        async with sessionmaker() as db:
            row = await db.get(Agent, agent_id)
        if row is None:
            return None
        return effective_state(row, stale_after)

    return state
