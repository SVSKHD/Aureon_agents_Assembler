"""The central agent registry (app/orchestrator/registry.py, docs/42). No network: httpx's
MockTransport stands in for REST agents and a dict stands in for the heartbeat table."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.v1 import orchestrator as orch_api
from app.auth.deps import get_current
from app.core.config import Settings
from app.db.session import get_session
from app.orchestrator.registry import (
    CentralRegistry,
    Manifest,
    RestAdapter,
    build_registry,
    builtin_manifests,
    internal_status,
    parse_external,
)

REQUIRED_AGENTS = {
    "freefall",
    "voice-studio",
    "sound-studio",
    "coding",
    "imaging",
    "trading",
    "research",
    "email",
    "calendar",
    "browser",
    "social-media",
    "aquakart",
    "fitness",
}


def _ext(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "weather-bot",
        "name": "Weather bot",
        "description": "An external test agent.",
        "version": "1.2.3",
        "adapter": "rest",
        "endpoint": "https://weather.example.test",
        "auth": "aureon_token",
        "audience": "freefall",
        "required_scopes": ["agents:read"],
    }
    base.update(over)
    return base


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _state(table: dict[str, str | None]):
    async def state(agent_id: str) -> str | None:
        return table.get(agent_id)

    return state


def _registry(
    manifests: list[Manifest],
    *,
    http: httpx.AsyncClient | None = None,
    table: dict[str, str | None] | None = None,
    clock: Clock | None = None,
) -> CentralRegistry:
    return CentralRegistry(
        manifests,
        http=http or httpx.AsyncClient(transport=httpx.MockTransport(_fail)),
        internal_state=_state(table or {}),
        clock=clock or Clock(),
    )


def _fail(request: httpx.Request) -> httpx.Response:  # pragma: no cover - a test bug if hit
    raise AssertionError(f"unexpected network call to {request.url}")


# --- manifests ------------------------------------------------------------------------------


def test_every_agent_named_in_the_brief_is_declared() -> None:
    ids = {m.id for m in builtin_manifests("")}
    assert REQUIRED_AGENTS <= ids


def test_unimplemented_agents_are_disabled_not_faked() -> None:
    by_id = {m.id: m for m in builtin_manifests("")}
    for agent in ("voice-studio", "sound-studio", "email", "calendar", "browser", "social-media"):
        assert by_id[agent].enabled is False, agent
        assert by_id[agent].endpoint == ""


def test_freefall_is_enabled_only_with_a_base_url() -> None:
    off = {m.id: m for m in builtin_manifests("")}["freefall"]
    on = {m.id: m for m in builtin_manifests("https://freefall.internal:8443")}["freefall"]
    assert off.enabled is False
    assert on.enabled is True and on.endpoint == "https://freefall.internal:8443"
    assert on.audience == "freefall" and on.auth == "aureon_token"
    assert on.constraints.requires_approval is True


def test_manifest_rejects_a_secret_field() -> None:
    with pytest.raises(ValidationError):
        Manifest.model_validate({**_ext(), "token": "must-not-be-here"})


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"id": "Bad_ID"}, "id"),
        ({"version": "v1"}, "version"),
        ({"endpoint": "ftp://x.example"}, "endpoint"),
        ({"endpoint": "https://user:pw@x.example"}, "credentials"),
        ({"endpoint": "https://x.example/?key=1"}, "query"),
        ({"endpoint": "https://"}, "endpoint"),
        ({"required_scopes": ["root:everything"]}, "unknown scopes"),
        ({"audience": "email"}, "audience"),
        ({"auth": "none", "audience": "freefall"}, "audience"),
        ({"capabilities": ["Bad Name"]}, "invalid name"),
    ],
)
def test_manifest_rejects_bad_values(over: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(_ext(**over))
    assert reason in str(exc.value)


def test_websocket_endpoint_needs_a_ws_scheme() -> None:
    with pytest.raises(ValidationError):
        Manifest.model_validate(_ext(adapter="websocket", endpoint="https://x.example"))
    ok = Manifest.model_validate(_ext(adapter="websocket", endpoint="wss://x.example/ws"))
    assert ok.adapter == "websocket"


def test_internal_agent_needs_internal_ids_and_no_endpoint() -> None:
    with pytest.raises(ValidationError):
        Manifest.model_validate(_ext(adapter="internal", endpoint="", internal_ids=[]))
    with pytest.raises(ValidationError):
        Manifest.model_validate(
            _ext(adapter="internal", endpoint="https://x.example", internal_ids=["coding"])
        )


def test_external_entries_are_validated_and_cannot_claim_builtin() -> None:
    taken = {"coding"}
    assert [m.id for m in parse_external([_ext()], taken)] == ["weather-bot"]
    with pytest.raises(ValueError, match="duplicate"):
        parse_external([_ext(id="coding", adapter="rest")], {"coding"})
    with pytest.raises(ValueError, match="builtin"):
        parse_external([_ext(builtin=True)], set())
    with pytest.raises(ValueError, match="invalid external agent"):
        parse_external([_ext(endpoint="ftp://nope")], set())


def test_build_registry_merges_builtins_and_externals(settings: Settings) -> None:
    s = settings.model_copy(update={"ORCH_EXTERNAL_AGENTS": [_ext()]})
    reg = build_registry(
        s, http=httpx.AsyncClient(transport=httpx.MockTransport(_fail)), internal_state=_state({})
    )
    ids = {m.id for m in reg.list()}
    assert REQUIRED_AGENTS <= ids and "weather-bot" in ids


def test_build_registry_refuses_a_bad_external_entry(settings: Settings) -> None:
    s = settings.model_copy(update={"ORCH_EXTERNAL_AGENTS": [_ext(id="coding", adapter="rest")]})
    with pytest.raises(ValueError, match="duplicate"):
        build_registry(
            s,
            http=httpx.AsyncClient(transport=httpx.MockTransport(_fail)),
            internal_state=_state({}),
        )


# --- health --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (None, "not_registered"),
        ("idle", "healthy"),
        ("busy", "healthy"),
        ("paused", "paused"),
        ("stale", "stale"),
        ("error", "degraded"),
        ("stopped", "unreachable"),
        ("weird", "unknown"),
    ],
)
def test_internal_states_map_to_health(state: str | None, expected: str) -> None:
    assert internal_status(state) == expected


async def test_rest_probe_healthy_degraded_and_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ok.example.test":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.host == "sick.example.test":
            return httpx.Response(503)
        raise httpx.ConnectError("refused: http://secret-host.internal:9999")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ok = Manifest.model_validate(_ext(endpoint="https://ok.example.test"))
    sick = Manifest.model_validate(_ext(endpoint="https://sick.example.test"))
    down = Manifest.model_validate(_ext(endpoint="https://down.example.test"))
    assert (await RestAdapter(http, ok).probe()).status == "healthy"
    assert (await RestAdapter(http, sick).probe()).detail == "http 503"
    probe = await RestAdapter(http, down).probe()
    assert probe.status == "unreachable"
    # The error names the exception class only, never the host or URL.
    assert probe.detail == "ConnectError" and "secret-host" not in str(probe)


async def test_health_of_an_internal_agent_is_the_worst_member() -> None:
    m = Manifest.model_validate(
        {
            "id": "research",
            "name": "Research",
            "description": "x",
            "version": "1.0.0",
            "adapter": "internal",
            "internal_ids": ["signal", "backtest"],
        }
    )
    reg = _registry([m], table={"signal": "idle", "backtest": "stale"})
    report = await reg.health("research")
    assert report.status == "stale"
    assert dict(report.members) == {"signal": "healthy", "backtest": "stale"}


async def test_disabled_agents_are_never_probed() -> None:
    off = [m for m in builtin_manifests("") if m.id == "email"]
    reg = _registry(off)  # the client would fail the test if it were called
    assert (await reg.health("email")).status == "not_registered"


async def test_websocket_and_mcp_report_unknown_never_healthy() -> None:
    ws = Manifest.model_validate(_ext(adapter="websocket", endpoint="wss://x.example/ws"))
    mcp = Manifest.model_validate(_ext(id="mcp-tools", adapter="mcp", endpoint="https://m.example"))
    reg = _registry([ws, mcp])
    assert (await reg.health("weather-bot")).status == "unknown"
    assert (await reg.health("mcp-tools")).status == "unknown"


async def test_health_is_cached_for_the_cache_window_and_fresh_bypasses_it() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200)

    clock = Clock()
    m = Manifest.model_validate(_ext(endpoint="https://ok.example.test"))
    reg = _registry(
        [m], http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=clock
    )
    await reg.health(m.id)
    await reg.health(m.id)
    assert calls["n"] == 1
    clock.now += 20  # past the 15 s window
    await reg.health(m.id)
    assert calls["n"] == 2
    await reg.health(m.id, fresh=True)
    assert calls["n"] == 3


async def test_a_failing_state_lookup_degrades_to_unknown_not_a_crash() -> None:
    async def broken(agent_id: str) -> str | None:
        raise ConnectionError("db down")

    m = Manifest.model_validate(
        {
            "id": "coding",
            "name": "Coding",
            "description": "x",
            "version": "1.0.0",
            "adapter": "internal",
            "internal_ids": ["coding"],
        }
    )
    reg = CentralRegistry(
        [m], http=httpx.AsyncClient(transport=httpx.MockTransport(_fail)), internal_state=broken
    )
    assert (await reg.health("coding")).status == "unknown"


def test_duplicate_ids_refused() -> None:
    m = Manifest.model_validate(_ext())
    with pytest.raises(ValueError, match="duplicate"):
        CentralRegistry(
            [m, m],
            http=httpx.AsyncClient(transport=httpx.MockTransport(_fail)),
            internal_state=_state({}),
        )


# --- HTTP routes ------------------------------------------------------------------------------


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _FakeDb:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    async def execute(self, _stmt: Any) -> _Rows:
        return _Rows(self._rows)


def _route_app(role: str, registry: CentralRegistry, rows: list[tuple[Any, ...]]) -> FastAPI:
    app = FastAPI()
    app.include_router(orch_api.router, prefix="/api")
    app.state.orch_registry = registry
    current = SimpleNamespace(
        user=SimpleNamespace(id=uuid.uuid4(), role=SimpleNamespace(name=role)),
        session=SimpleNamespace(id=uuid.uuid4()),
        token="t",
    )
    app.dependency_overrides[get_current] = lambda: current
    app.dependency_overrides[get_session] = lambda: _FakeDb(rows)
    return app


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def test_agent_list_shows_health_and_hides_endpoints_from_users() -> None:
    external = Manifest.model_validate(_ext(endpoint="https://weather.example.test"))
    reg = CentralRegistry(
        [*builtin_manifests(""), external],
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
        internal_state=_state({"coding": "idle"}),
    )
    rows = [("coding", "ok", 4), ("coding", "failed", 1)]
    app_user = _route_app("user", reg, rows)
    async with await _client(app_user) as c:
        r = await c.get("/api/v1/orchestrator/agents")
    assert r.status_code == 200
    items = {i["id"]: i for i in r.json()["items"]}
    assert items["weather-bot"]["endpoint"] is None  # addresses are admin-only
    assert items["weather-bot"]["health"]["status"] == "healthy"
    assert items["coding"]["health"]["status"] == "healthy"
    assert items["coding"]["resource_usage"] == {"runs_24h": 5, "failed_24h": 1}
    assert items["email"]["health"]["status"] == "not_registered"
    assert items["email"]["resource_usage"] is None


async def test_admin_sees_the_endpoint() -> None:
    m = Manifest.model_validate(_ext(enabled=True, endpoint="https://weather.example.test"))
    reg = CentralRegistry(
        [m],
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
        internal_state=_state({}),
    )
    app_admin = _route_app("admin", reg, [])
    async with await _client(app_admin) as c:
        r = await c.get("/api/v1/orchestrator/agents/weather-bot")
    assert r.status_code == 200
    assert r.json()["endpoint"] == "https://weather.example.test"
    assert r.json()["health"]["status"] == "healthy"
    assert r.json()["resource_usage"] is None  # external agents report no in-repo usage


async def test_unknown_agent_is_404() -> None:
    reg = _registry([])
    app = _route_app("user", reg, [])
    async with await _client(app) as c:
        r1 = await c.get("/api/v1/orchestrator/agents/nope")
        r2 = await c.get("/api/v1/orchestrator/agents/nope/health")
    assert r1.status_code == 404 and r2.status_code == 404


async def test_health_endpoint_reports_the_agent_id() -> None:
    reg = _registry([Manifest.model_validate(_ext(enabled=False, endpoint=""))])
    app = _route_app("user", reg, [])
    async with await _client(app) as c:
        r = await c.get("/api/v1/orchestrator/agents/weather-bot/health")
    assert r.json()["agent_id"] == "weather-bot"
    assert r.json()["status"] == "not_registered"


async def test_registry_missing_from_app_state_is_503() -> None:
    app = FastAPI()
    app.include_router(orch_api.router, prefix="/api")
    app.dependency_overrides[get_current] = lambda: SimpleNamespace(
        user=SimpleNamespace(id=uuid.uuid4(), role=SimpleNamespace(name="user")),
        session=SimpleNamespace(id=uuid.uuid4()),
        token="t",
    )
    app.dependency_overrides[get_session] = lambda: _FakeDb([])
    async with await _client(app) as c:
        r = await c.get("/api/v1/orchestrator/agents")
    assert r.status_code == 503
