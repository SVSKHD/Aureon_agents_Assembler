# 42 — Central agent registry (Phase 3)

One manifest per agent, one health answer per agent, and four ways to reach an agent. Code:
`app/orchestrator/registry.py`. Routes: `app/api/v1/orchestrator.py`. Tests:
`tests/test_orchestrator_registry.py`.

## Routes (signed in, read-only)

| Method | Path | Returns |
|---|---|---|
| GET | `/api/v1/orchestrator/agents` | every agent: manifest, health, 24-hour run counts for internal agents |
| GET | `/api/v1/orchestrator/agents/{id}` | one agent, with its health and run counts |
| GET | `/api/v1/orchestrator/agents/{id}/health?fresh=` | health only; `fresh=true` skips the 15-second cache |

Endpoint addresses are returned to admins only. Non-admins get `endpoint: null`. The routes are
hidden from the UI manifest (`app/api/ui.py`, the `/api/v1/orchestrator/` rule), so they are
for tools and the SPASTA backend, not a button.

## The manifest

| Field | Meaning |
|---|---|
| `id` | slug, `^[a-z][a-z0-9-]{1,47}$`, unique |
| `name`, `description` | human text, bounded |
| `version` | `x.y.z` (SemVer core) |
| `capabilities`, `actions` | lowercase dotted names, e.g. `devices.approve` |
| `required_scopes` | token scopes a caller needs (external agents), from `app/orchestrator/scopes.py` |
| `required_role` | `user` or `admin` for internal agents (the signed-in role needed) |
| `adapter` | `rest`, `internal`, `websocket` or `mcp` |
| `endpoint` | `http(s)` for rest and mcp, `ws(s)` for websocket; no credentials, query or fragment |
| `internal_ids` | heartbeat IDs of the in-process agents this one aggregates (internal adapter) |
| `health_path` | REST health path, default `/v1/health` |
| `auth` | `aureon_token` (Aureon mints a token for `audience`), `internal` or `none` |
| `constraints` | `max_concurrency`, `timeout_seconds`, `requires_approval`, `streaming` |
| `enabled` | `false` = declared but not running; reports `not_registered` and is never probed |

`extra="forbid"`: a manifest cannot carry a secret, because an unknown key is an error.

## Built-in agents

| ID | Adapter | Status |
|---|---|---|
| `freefall` | rest | enabled only when `FREEFALL_BASE_URL` is set (docs/43) |
| `coding` | internal (`coding`) | existing (docs/05) |
| `imaging` | internal (`imaging`) | existing (docs/04) |
| `trading` | internal (`dhan-feed`, `mt5-bot`) | existing (docs/11–12) |
| `research` | internal (market data, signals, backtest, ai-research, screener, …) | existing (docs/13, docs/37–38) |
| `claude` | internal (`claude`) | the reasoning layer (the Claude gateway) |
| `voice-studio`, `sound-studio` | rest | **disabled**: not implemented here (interfaces in docs/44) |
| `email`, `calendar`, `browser`, `social-media`, `aquakart` | rest | **disabled**: not implemented in this repository |

Disabled agents are declared so the registry lists the full set the brief names. They are never
shown as healthy.

External agents come from `ORCH_EXTERNAL_AGENTS`, a JSON list of manifests. Each entry is validated
at startup. A duplicate ID, an entry claiming `builtin: true`, or a bad endpoint stops the API from
starting, which is the intended behaviour for bad configuration.

## Health

Each status has one meaning:

| Status | Meaning |
|---|---|
| `healthy` | reachable and answering (2xx for REST; `idle` or `busy` for internal) |
| `paused` | an admin paused the agent (internal) |
| `degraded` | REST answered with a non-2xx code, or the internal agent reported `error` |
| `stale` | an internal agent has not heartbeated within `AGENT_STALE_SECONDS` |
| `unreachable` | REST did not answer, or the internal process stopped |
| `not_registered` | disabled, or an internal agent that has never registered |
| `unknown` | no probe exists yet (websocket, mcp), or the state lookup failed |

- **Aggregates** (an internal agent with several `internal_ids`) report the worst member. The
  ranking is `healthy < paused < degraded < stale < unreachable < not_registered < unknown`.
- **Caching:** 15 seconds per agent, so a dashboard refresh does not probe every service.
- **Errors never echo a URL.** A failed REST probe reports only the exception class name
  (for example `ConnectError`), because an endpoint may name an internal host.
- **A failing state lookup** (the database is down) reports `unknown` for that member. It does not
  fail the whole listing.

## Adapters

| Adapter | Probe | Status today |
|---|---|---|
| `rest` | `GET {endpoint}{health_path}`, 2xx = healthy, timeout from `constraints.timeout_seconds` | implemented |
| `internal` | reads `agents.agents` through the same `effective_state` rule as `/api/agents` | implemented |
| `websocket` | none yet | declared; reports `unknown` |
| `mcp` | none yet | declared; reports `unknown`. The Claude CLI runs with no MCP servers (docs/40 §11). |

## Resource usage

- **Internal agents:** runs and failed runs in the last 24 hours, from `agents.agent_runs`. Counts
  only; the table stores IDs, never prompts or content.
- **External agents:** `null`. Their usage is not visible to Aureon yet.
- **Token and cost usage** per agent is already in `ai.usage` (docs/26) and is not repeated here.
  Quota routing on top of it is Phase 7, deferred (docs/40).

## What this does not do

- It does not route a request to an agent. Routing is a separate step that the task engine
  (Phase 4, deferred) will use.
- It does not call an agent's actions, only its health. Freefall actions are in docs/43.
- It does not discover agents on the network. Every external agent is listed by hand in config.
