"""Every route's auth dependency, enumerated (docs/17-security-review.md §1).

- Every route except an explicit public allowlist requires a signed-in user.
- Every non-GET route requires CSRF (or is public by design).
- The set of admin-only routes is pinned: adding or dropping one fails this test, so the
  change is reviewed on purpose.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import Settings
from app.main import create_app
from tests.routes import api_routes, other_paths

PUBLIC = {
    ("GET", "/api/health"),
    ("GET", "/api/health/ready"),
    ("POST", "/api/auth/login"),  # rate-limited per (email, IP) and per IP
    # Read-only public data for the frontend, rate-limited per IP (docs/02, D-backend).
    ("GET", "/api/public/shares/{doc_id}"),
    ("GET", "/api/public/forex"),
    # The published profile, private parts removed server-side (docs/53-profile.md).
    ("GET", "/api/public/profile"),
    ("GET", "/api/public/profile/{handle}"),
    ("GET", "/api/public/profile/{handle}/images/{image_id}"),
    # One approved file for a platform to download: a random secret in the path, valid only
    # while its post is being prepared (docs/54-studio.md).
    ("GET", "/api/public/studio-media/{token}"),
    # OAuth redirect back from a platform: accepts a code only for the login this browser
    # started (state = one-time cookie); a signed-in, CSRF-checked request finishes it.
    ("GET", "/api/v1/studio/oauth/{platform}/callback"),
    # GitHub webhook receiver: authenticated by its HMAC signature instead (docs/20).
    ("POST", "/api/v1/github/webhooks"),
    # MT5 bot push: machine-to-machine, bearer MT5_INGEST_TOKEN instead (docs/12 §3).
    ("POST", "/api/trading/mt5/ingest"),
    # Orchestrator: the JWKS is public keys only; whoami verifies its own bearer token (docs/41).
    ("GET", "/api/v1/orchestrator/jwks"),
    ("GET", "/api/v1/orchestrator/whoami"),
    # MT5 records API writes (1.7.x bot): bearer MT5_RECORDS_TOKEN instead (docs/36).
    ("POST", "/api/trading/mt5/records"),
    ("POST", "/api/trading/mt5/bars"),
    # KRATOS research AI route: machine-to-machine, bearer KRATOS_AI_TOKEN instead (docs/39).
    ("POST", "/api/v1/kratos/ai/complete"),
    ("GET", "/api/v1/kratos/ai/config"),
    # Dhan login callback: only redirects the browser to the SPA with the tokenId; the
    # exchange is POST /consume (admin + CSRF + a login started from that session).
    ("GET", "/api/v1/dhan/auth/callback"),
    ("GET", "/api/v1/dhan/auth/callback/"),
    # Aureon V1.6.3 liveness for the Windows box / deploy checks: {"ok": true} or 503 only.
    ("GET", "/api/v1/aureon/healthz"),
    # Music render downloads: short-lived HMAC-signed URLs instead, rate-limited per IP (docs/46).
    ("GET", "/api/v1/music/renders/{job_id}/file"),
}
# Aureon V1.6.3 machine API (docs/34): no session and no CSRF; each route instead carries
# the role bearer-token dependency `aureon_role` (app/aureon/auth.py), checked below.
AUREON_MACHINE = {
    ("GET", "/api/v1/aureon/readyz"),
    ("GET", "/api/v1/chart"),
    ("GET", "/api/v1/ingest/control"),
    ("GET", "/api/v1/ingest/daily_pnl"),
    ("GET", "/api/v1/ingest/health_summary"),
    ("GET", "/api/v1/ingest/last_bar"),
    ("GET", "/api/v1/ingest/recent_signal"),
    ("GET", "/api/v1/ingest/risk"),
    ("GET", "/api/v1/ingest/state"),
    ("GET", "/api/v1/ingest/trade_by_ticket"),
    ("GET", "/api/v1/ingest/trades_open"),
    ("GET", "/api/v1/review"),
    ("GET", "/api/v1/review/latest"),
    ("GET", "/api/v1/review/reports"),
    ("GET", "/api/v1/review/reports/{rid}"),
    ("GET", "/api/v1/review/reports/{rid}/files/{name}"),
    ("GET", "/api/v1/risk"),
    ("GET", "/api/v1/signals"),
    ("GET", "/api/v1/signals/{sid}"),
    ("GET", "/api/v1/status"),
    ("GET", "/api/v1/trades"),
    ("PATCH", "/api/v1/ingest/trade/{tid}"),
    ("POST", "/api/v1/admin/review/run"),
    ("POST", "/api/v1/admin/risk/clear"),
    ("POST", "/api/v1/decisions"),
    ("POST", "/api/v1/ingest/alert"),
    ("POST", "/api/v1/ingest/bars"),
    ("POST", "/api/v1/ingest/control"),
    ("POST", "/api/v1/ingest/heartbeat"),
    ("POST", "/api/v1/ingest/jobs/claim"),
    ("POST", "/api/v1/ingest/jobs/{jid}/finish"),
    ("POST", "/api/v1/ingest/jobs/{jid}/renew"),
    ("POST", "/api/v1/ingest/mt5_deals"),
    ("POST", "/api/v1/ingest/risk"),
    ("POST", "/api/v1/ingest/risk_event"),
    ("POST", "/api/v1/ingest/trade"),
    ("POST", "/api/v1/ingest/trade_event"),
}
# Aureon Music machine API (docs/46): no session and no CSRF; each route carries the API-key /
# Aureon-token dependency `music_key` (app/music/auth.py), checked below.
MUSIC_MACHINE = {
    ("GET", "/api/v1/music/health"),
    ("GET", "/api/v1/music/tracks"),
    ("GET", "/api/v1/music/tracks/{track_id}"),
    ("GET", "/api/v1/music/tracks/{track_id}/preview"),
    ("POST", "/api/v1/music/tracks/upload"),
    ("POST", "/api/v1/music/tracks/import"),
    ("PATCH", "/api/v1/music/tracks/{track_id}"),
    ("DELETE", "/api/v1/music/tracks/{track_id}"),
    ("POST", "/api/v1/music/tracks/{track_id}/usage"),
    ("GET", "/api/v1/music/categories"),
    ("POST", "/api/v1/music/recommend"),
    ("POST", "/api/v1/music/render"),
    ("GET", "/api/v1/music/jobs/{job_id}"),
    ("DELETE", "/api/v1/music/jobs/{job_id}"),
    ("GET", "/api/v1/music/stats"),
}
# Public routes that change state, each with its own authentication.
PUBLIC_UNSAFE = {
    "/api/auth/login",
    "/api/v1/github/webhooks",
    "/api/trading/mt5/ingest",
    "/api/trading/mt5/records",
    "/api/trading/mt5/bars",
    "/api/v1/kratos/ai/complete",
}
# Public routes that must carry the per-IP limiter dependency.
PUBLIC_RATE_LIMITED = {p for m, p in PUBLIC if p.startswith("/api/public/")}

ADMIN = {
    # Claude gateway (docs/26-ai-providers.md): spend, and the agents' write requests.
    ("GET", "/api/ai/usage"),
    ("GET", "/api/ai/approvals"),
    ("POST", "/api/ai/approvals/{approval_id}"),
    # DevOps dashboard (docs/32): admin only, like the GitHub data it is built from.
    ("GET", "/api/v1/github/actions/monitor/deploys/{run_id}/progress"),
    ("GET", "/api/v1/github/actions/monitor/deploys/{run_id}/logs"),
    ("GET", "/api/v1/devops/overview"),
    ("GET", "/api/v1/devops/repositories"),
    ("GET", "/api/v1/devops/events"),
    ("GET", "/api/v1/devops/builds"),
    ("GET", "/api/v1/devops/deployments"),
    ("GET", "/api/v1/devops/services"),
    ("GET", "/api/v1/devops/feed"),
    ("GET", "/api/v1/devops/stream"),
    ("GET", "/api/v1/devops/notifications"),
    ("POST", "/api/v1/devops/notifications/read"),
    ("GET", "/api/v1/devops/notifications/preferences"),
    ("PUT", "/api/v1/devops/notifications/preferences"),
    ("POST", "/api/v1/dhan/auth/start"),
    ("POST", "/api/v1/dhan/auth/consume"),
    ("DELETE", "/api/v1/dhan/auth/session"),
    ("POST", "/api/v1/dhan/auth/verify"),
    # Market-data recovery: admin (not a trading permission), cooldown + audit (docs/28).
    ("POST", "/api/v1/dhan/feed/reconnect"),
    ("GET", "/api/v1/settings"),
    ("PUT", "/api/v1/settings/{key}"),
    ("DELETE", "/api/v1/settings/{key}"),
    ("POST", "/api/v1/settings/{key}/test"),
    ("GET", "/api/v1/settings/diagnostics"),
    ("POST", "/api/v1/settings/reload"),
    ("POST", "/api/v1/settings/{key}/reveal"),
    ("PUT", "/api/finance/portfolio-profiles/{profile_id}"),
    ("POST", "/api/finance/claim"),
    ("GET", "/api/agents/{agent_id}/logs"),
    ("POST", "/api/agents/{agent_id}/pause"),
    ("POST", "/api/agents/{agent_id}/resume"),
    ("GET", "/api/scheduler/jobs"),
    ("POST", "/api/scheduler/jobs/{job_id}/pause"),
    ("POST", "/api/scheduler/jobs/{job_id}/resume"),
    ("POST", "/api/scheduler/jobs/{job_id}/run"),
    ("GET", "/api/system/status"),
    # Profile editor (docs/53-profile.md)
    ("GET", "/api/v1/profile"),
    ("GET", "/api/v1/profile/{handle}"),
    ("PUT", "/api/v1/profile/{handle}/draft"),
    ("POST", "/api/v1/profile/{handle}/publish"),
    ("POST", "/api/v1/profile/{handle}/unpublish"),
    ("GET", "/api/v1/profile/{handle}/preview"),
    ("POST", "/api/v1/profile/{handle}/images"),
    ("GET", "/api/v1/profile/{handle}/images/{image_id}"),
    # Spasta Studio (docs/54-studio.md)
    ("GET", "/api/v1/studio/grants"),
    ("GET", "/api/v1/studio/health"),
    ("GET", "/api/v1/studio/publishing/setup"),
    ("PUT", "/api/v1/studio/brands/{brand}/grants/{user_id}"),
    ("DELETE", "/api/v1/studio/brands/{brand}/grants/{user_id}"),
    ("PUT", "/api/v1/studio/brands/{brand}/retention"),
    # Storage Manager (docs/52-storage.md)
    ("GET", "/api/v1/storage/overview"),
    ("GET", "/api/v1/storage/folders"),
    ("GET", "/api/v1/storage/items"),
    ("GET", "/api/v1/storage/items/{item_id}/preview"),
    ("GET", "/api/v1/storage/duplicates"),
    ("GET", "/api/v1/storage/trash"),
    ("GET", "/api/v1/storage/operations"),
    ("GET", "/api/v1/storage/operations/{operation_id}"),
    ("POST", "/api/v1/storage/plans"),
    ("POST", "/api/v1/storage/plans/{plan_id}/execute"),
    ("PUT", "/api/v1/storage/config"),
    ("GET", "/api/v1/system/integrations"),
    ("POST", "/api/trading/accounts"),
    ("POST", "/api/trading/accounts/{account_id}/mode/live-token"),
    ("POST", "/api/trading/accounts/{account_id}/mode"),
    ("PUT", "/api/trading/accounts/{account_id}/risk-policy"),
    ("GET", "/api/trading/agents/{agent_id}/logs"),
    ("PUT", "/api/trading/mt5/instruments/{symbol}"),
    ("POST", "/api/trading/strategies"),
    ("POST", "/api/trading/order-intents/{intent_id}/approve"),
    ("POST", "/api/trading/accounts/{account_id}/paper/reconcile"),
    ("GET", "/api/repos"),
    ("GET", "/api/repos/{name}/branches"),
    ("GET", "/api/repos/{name}/tree"),
    ("GET", "/api/repos/{name}/file"),
    ("GET", "/api/repos/{name}/commits"),
    ("POST", "/api/code/analyze"),
    ("POST", "/api/code/tasks"),
    ("GET", "/api/code/tasks"),
    ("GET", "/api/code/tasks/{task_id}"),
    ("GET", "/api/code/tasks/{task_id}/diff"),
    ("POST", "/api/code/tasks/{task_id}/approve"),
    ("POST", "/api/code/tasks/{task_id}/reject"),
    ("GET", "/api/v1/github/actions/monitor"),
    ("GET", "/api/code/git/repos"),
    ("POST", "/api/code/git/clone"),
    ("POST", "/api/code/git/pull"),
    ("POST", "/api/code/git/push"),
    ("GET", "/api/code/git/ops"),
    ("GET", "/api/code/git/ops/{op_id}"),
    # Phase 15 GitHub foundation: admin only, GETs included (docs/18-github-foundation.md).
    ("GET", "/api/v1/github/connection"),
    ("POST", "/api/v1/github/connection/check"),
    ("GET", "/api/v1/github/repositories"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/branches"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/commits"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/tree"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/contents/{path:path}"),
    # Phase 16 issues + PRs + approval gate: admin only (docs/19-github-issues-prs.md).
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/issues"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/issues"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}"),
    ("PATCH", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/close"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/reopen"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/comments"),
    ("PATCH", "/api/v1/github/repositories/{owner}/{repo}/issues/comments/{comment_id}"),
    ("DELETE", "/api/v1/github/repositories/{owner}/{repo}/issues/comments/{comment_id}"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/labels"),
    ("DELETE", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/labels/{name:path}"),
    ("PUT", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/lock"),
    ("DELETE", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/lock"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/links"),
    ("DELETE", "/api/v1/github/repositories/{owner}/{repo}/issues/{n}/links"),
    ("GET", "/api/v1/github/links"),
    ("GET", "/api/v1/github/operations"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/pulls"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}"),
    ("PATCH", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/files"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/diff"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/commits"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/merge-status"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/comments"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/comments"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/issue-comments"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/issue-comments"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/reviews"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/reviews"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/merge"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/force-push"),
    ("PUT", "/api/v1/github/repositories/{owner}/{repo}/branch-protection/{branch:path}"),
    ("DELETE", "/api/v1/github/repositories/{owner}/{repo}/branch-protection/{branch:path}"),
    ("DELETE", "/api/v1/github/repositories/{owner}/{repo}/branches/{branch:path}"),
    ("PATCH", "/api/v1/github/repositories/{owner}/{repo}/settings"),
    ("PUT", "/api/v1/github/repositories/{owner}/{repo}/actions-permissions"),
    ("GET", "/api/v1/approvals"),
    ("GET", "/api/v1/approvals/{approval_id}"),
    ("POST", "/api/v1/approvals/{approval_id}/approve"),
    ("POST", "/api/v1/approvals/{approval_id}/deny"),
    # Phase 20 approval engine, audit log and voice navigation (docs/23-approval-engine.md).
    ("GET", "/api/v1/approvals/inbox"),
    ("GET", "/api/v1/approvals/stream"),
    ("GET", "/api/v1/approvals/policies"),
    ("PUT", "/api/v1/approvals/policies"),
    ("POST", "/api/v1/approvals/reauth"),
    ("DELETE", "/api/v1/approvals/reauth"),
    ("GET", "/api/v1/approvals/{approval_id}/events"),
    ("GET", "/api/v1/audit/events"),
    ("POST", "/api/v1/voice/intent"),
    # Phase 18 incidents + self-repair: admin only (docs/21-self-repair.md).
    ("GET", "/api/v1/repairs/status"),
    ("GET", "/api/v1/repairs/incidents"),
    ("GET", "/api/v1/repairs/incidents/{incident_id}"),
    ("POST", "/api/v1/repairs/incidents/{incident_id}/resolve"),
    ("POST", "/api/v1/repairs/incidents/{incident_id}/ignore"),
    ("GET", "/api/v1/repairs"),
    ("GET", "/api/v1/repairs/{repair_id}"),
    ("POST", "/api/v1/repairs"),
    ("POST", "/api/v1/repairs/{repair_id}/cancel"),
    ("POST", "/api/v1/repairs/{repair_id}/retry"),
    # Phase 17 Actions: admin only (docs/20-github-actions-webhooks.md).
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/actions/workflows"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/actions/runs"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/actions/runs/{run_id}"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/actions/runs/{run_id}/jobs"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/actions/runs/{run_id}/logs"),
    ("GET", "/api/v1/github/repositories/{owner}/{repo}/actions/jobs/{job_id}/logs"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/actions/workflows/{workflow}/dispatch"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/actions/runs/{run_id}/rerun"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/actions/runs/{run_id}/rerun-failed"),
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/actions/runs/{run_id}/cancel"),
    # Phase 19 Claude review: admin only (docs/22-claude-review.md).
    ("POST", "/api/v1/github/repositories/{owner}/{repo}/pulls/{n}/claude-review"),
    ("GET", "/api/v1/reviews"),
    ("GET", "/api/v1/reviews/{review_id}"),
    ("POST", "/api/v1/reviews/{review_id}/publish"),
    # Freefall relay (docs/43): admin only, every write CSRF-protected and audited.
    ("GET", "/api/v1/orchestrator/freefall/health"),
    ("GET", "/api/v1/orchestrator/freefall/capabilities"),
    ("GET", "/api/v1/orchestrator/freefall/devices"),
    ("POST", "/api/v1/orchestrator/freefall/devices/pairing/approve"),
    ("DELETE", "/api/v1/orchestrator/freefall/devices/{device_id}"),
    ("POST", "/api/v1/orchestrator/freefall/sessions"),
    ("GET", "/api/v1/orchestrator/freefall/sessions/{session_id}"),
    ("POST", "/api/v1/orchestrator/freefall/sessions/{session_id}/authorize"),
    ("POST", "/api/v1/orchestrator/freefall/sessions/{session_id}/stop"),
    ("POST", "/api/v1/orchestrator/freefall/tasks"),
    ("GET", "/api/v1/orchestrator/freefall/tasks/{task_id}"),
    ("POST", "/api/v1/orchestrator/freefall/tasks/{task_id}/cancel"),
    ("GET", "/api/v1/orchestrator/freefall/tasks/{task_id}/events"),
    ("POST", "/api/v1/orchestrator/freefall/emergency-stop"),
    ("GET", "/api/v1/orchestrator/freefall/screen"),
    # Aureon Music clients and API keys (docs/46): admin session + CSRF, every write audited.
    ("GET", "/api/v1/music/admin/clients"),
    ("POST", "/api/v1/music/admin/clients"),
    ("PATCH", "/api/v1/music/admin/clients/{client_id}"),
    ("GET", "/api/v1/music/admin/clients/{client_id}/keys"),
    ("POST", "/api/v1/music/admin/clients/{client_id}/keys"),
    ("DELETE", "/api/v1/music/admin/clients/{client_id}/keys/{key_id}"),
    ("POST", "/api/v1/music/admin/clients/{client_id}/keys/{key_id}/regenerate"),
    # Phase 2 plugin registry: lifecycle changes and workflow versions (admin + CSRF, audited).
    ("POST", "/api/v1/plugins/{plugin_id}/versions/{version}/lifecycle"),
    ("POST", "/api/v1/workflows/{workflow_id}/versions"),
    # Phase 3 plugin lifecycle and imports (admin + CSRF, audited; activation needs an
    # executed plugin.version approval).
    ("POST", "/api/v1/plugins/imports"),
    ("POST", "/api/v1/plugins/{plugin_id}/versions/{version}/validate"),
    ("POST", "/api/v1/plugins/{plugin_id}/versions/{version}/request-approval"),
    ("POST", "/api/v1/plugins/{plugin_id}/versions/{version}/activate"),
    ("POST", "/api/v1/plugins/{plugin_id}/versions/{version}/disable"),
    ("POST", "/api/v1/plugins/{plugin_id}/versions/{version}/revoke"),
}

SAFE = {"GET", "HEAD", "OPTIONS"}


def _pairs(settings: Settings) -> list[tuple[str, str, frozenset[str]]]:
    app = create_app(settings)
    routes = api_routes(app)
    assert len(routes) > 50, "route walk found too few routes"
    return [(m, r.path, r.deps) for r in routes for m in r.methods if m != "HEAD"]


def test_every_route_requires_auth_except_the_public_allowlist(settings: Settings) -> None:
    pairs = _pairs(settings)
    found = {(m, p) for m, p, _ in pairs}
    assert found >= PUBLIC, f"public routes missing: {PUBLIC - found}"
    unauthenticated = sorted(
        (m, p)
        for m, p, deps in pairs
        if (m, p) not in PUBLIC | AUREON_MACHINE | MUSIC_MACHINE and "get_current" not in deps
    )
    assert unauthenticated == [], unauthenticated
    # The allowlist itself stays unauthenticated (login must work signed out).
    for m, p, deps in pairs:
        if (m, p) in PUBLIC:
            assert "get_current" not in deps, (m, p)
            assert m in SAFE or p in PUBLIC_UNSAFE, (m, p)
        if p in PUBLIC_RATE_LIMITED:
            assert "rate_limited" in deps, (m, p)
        if (m, p) in AUREON_MACHINE:
            assert "aureon_role" in deps and "get_current" not in deps, (m, p)
        if (m, p) in MUSIC_MACHINE:
            assert "music_key" in deps and "get_current" not in deps, (m, p)
        if p.startswith("/api/v1/music/") and not p.startswith("/api/v1/music/admin/"):
            assert (m, p) in MUSIC_MACHINE | PUBLIC, f"unpinned music route: {(m, p)}"
    assert found >= AUREON_MACHINE, f"aureon routes missing: {AUREON_MACHINE - found}"
    assert found >= MUSIC_MACHINE, f"music routes missing: {MUSIC_MACHINE - found}"


def test_every_unsafe_route_requires_csrf(settings: Settings) -> None:
    missing = sorted(
        (m, p)
        for m, p, deps in _pairs(settings)
        if m not in SAFE
        and (m, p) not in PUBLIC
        and not ((m, p) in AUREON_MACHINE and "aureon_role" in deps)
        and not ((m, p) in MUSIC_MACHINE and "music_key" in deps)
        and "require_csrf" not in deps
    )
    assert missing == [], f"state-changing routes without CSRF: {missing}"


def test_admin_routes_are_pinned(settings: Settings) -> None:
    admin = {(m, p) for m, p, deps in _pairs(settings) if "require_admin" in deps}
    assert admin == ADMIN, {"unexpected": admin - ADMIN, "missing": ADMIN - admin}


# WebSocket routes are invisible to the dependency audit above (they authenticate inside the
# handler), so each one is pinned here and has its own sign-in / Origin tests:
# /api/trading/live/ws -> tests/test_live_api.py (docs/38 §5).
WEBSOCKETS = {"/api/trading/live/ws"}


def test_no_websocket_or_mounted_apps_beyond_the_pinned_ones(settings: Settings) -> None:
    app = create_app(settings)
    extra = [
        p for p in other_paths(app) if not p.startswith(("/api/docs", "/api/openapi", "/docs"))
    ]
    assert sorted(extra) == sorted(WEBSOCKETS)


def test_prod_app_has_no_docs_or_openapi(data_root: Path) -> None:
    prod = Settings(
        ENV="prod",
        DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/none",
        SECRET_KEY="Zq8-vR2_kLm4Np7Xs1Tb9Wc3Yd6Fg0Hj5Ae",
        DATA_ROOT=data_root,
    )
    app = create_app(prod)
    assert set(other_paths(app)) == WEBSOCKETS  # no docs, no openapi, no mounts
    assert app.openapi_url is None and app.docs_url is None


@pytest.mark.parametrize("path", ["/api/openapi.json", "/api/docs"])
async def test_docs_need_a_session_even_outside_prod(client: object, path: str) -> None:
    """docs/ui-manifest.md: the OpenAPI document maps every route, so it is never public;
    Swagger (dev only) is behind the session too."""
    r = await client.get(path)  # type: ignore[attr-defined]
    assert r.status_code == 401
