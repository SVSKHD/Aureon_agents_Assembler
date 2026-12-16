# 43 — Freefall adapter and mock (Phase 5)

Freefall is a separately deployed service, developed in its own repository. This repository holds
only Aureon's side: a typed client, the admin routes that expose it to SPASTA, and a **mock** of the
proposed API for development and tests.

> **The mock is not Freefall, and this work does not establish production connectivity.** Every
> response the mock sends says `"mock": true`. The real service has not been integrated, and no
> test here reaches it.

Code: `app/orchestrator/freefall/` (`client.py`, `mock.py`). Routes: `app/api/v1/orchestrator.py`
(`/api/v1/orchestrator/freefall/*`). Tests: `tests/test_freefall_contract.py` (client ↔ mock, 45
tests) and `tests/test_freefall_routes.py` (routes → client → mock, 9 tests).

## Configuration

| Variable | Meaning |
|---|---|
| `FREEFALL_BASE_URL` | Base URL of the Freefall service, e.g. `https://freefall.internal:8443`. Blank = the adapter is off (routes answer 503). Must be `http` or `https`. |
| `FREEFALL_TIMEOUT_SECONDS` | Per-request timeout, default 10 s. |
| `ORCH_SIGNING_KEY`, `ORCH_TOKEN_ISSUER` | Required too: every Freefall call carries a token Aureon signs (docs/41). |

## Authentication

There is **no shared static secret** between Aureon and Freefall. Each call carries a fresh token:

| Claim | Value |
|---|---|
| `iss` | `ORCH_TOKEN_ISSUER` |
| `aud` | `freefall` |
| `scope` | the one scope the operation needs (table below) |
| `sub` | `user:<id>` when acting for a signed-in admin, otherwise `svc:aureon-orchestrator` |
| `act.sub` | `svc:aureon-orchestrator` when acting for a person (RFC 8693), so Freefall sees who asked **and** which service acted |
| `exp` | 120 seconds after issue |

Freefall must verify these tokens against `{ORCH_TOKEN_ISSUER}/jwks` and apply the rules in
docs/41 (signature, `iss`, `aud`, `exp`, `typ`, scopes, revocation, and a replay check on writes).

## Operations

| Adapter method | HTTP | Scope | Notes |
|---|---|---|---|
| `health()` | `GET /v1/health` | none | the only call with no token |
| `capabilities()` | `GET /v1/capabilities` | `freefall:read` | lists what is implemented and what is `not_supported` |
| `list_devices()` | `GET /v1/devices` | `freefall:read` | only the caller's devices |
| `approve_pairing(code, user_id)` | `POST /v1/devices/pairing/approve` | `freefall:devices:manage` | body `{pairing_code, user_id}` |
| `revoke_device(id)` | `DELETE /v1/devices/{deviceId}` | `freefall:devices:manage` | stops that device's sessions |
| `create_session(device, mode)` | `POST /v1/sessions` | `freefall:sessions:manage` | mode `observe`, `control` or `background` |
| `get_session(id)` | `GET /v1/sessions/{sessionId}` | `freefall:read` | |
| `authorize_session(id, duration, scopes)` | `POST /v1/sessions/{sessionId}/authorize` | `freefall:sessions:manage` | the driving grant: 60–3600 s |
| `stop_session(id, reason)` | `POST /v1/sessions/{sessionId}/stop` | `freefall:sessions:manage` | idempotent |
| `submit_task(...)` | `POST /v1/tasks` | `freefall:tasks:manage` | `Idempotency-Key` header, required |
| `get_task(id)` | `GET /v1/tasks/{taskId}` | `freefall:read` | |
| `cancel_task(id)` | `POST /v1/tasks/{taskId}/cancel` | `freefall:tasks:manage` | 409 once the task has finished |
| `stream_task_events(id)` | `GET /v1/tasks/{taskId}/events` | `freefall:read` | `text/event-stream`; see below |

The paths and operations match the proposed contract in the brief. The **request and response
bodies are Aureon's proposal**, not something Freefall has published. Field names are snake_case
(`device_id`, `duration_seconds`, `pairing_code`). Freefall's team must confirm them before
integration.

### Mapping from the brief's list

| Brief | Where |
|---|---|
| Health check | `health()` |
| Capability discovery | `capabilities()` |
| Device listing, pairing approval, revocation | `list_devices`, `approve_pairing`, `revoke_device` |
| Session creation, drive session authorization | `create_session`, `authorize_session` |
| Screen observation | **not in the proposed contract.** `GET /api/v1/orchestrator/freefall/screen` returns `501 not_in_contract`. The client has no method for it (a test checks this). |
| Background execution | `submit_task(background=True)`, which needs the background scope |
| Task submission, status, cancellation | `submit_task`, `get_task`, `cancel_task` |
| Emergency stop | Freefall has no global stop. `POST /api/v1/orchestrator/freefall/emergency-stop` calls `stop_session` for each listed session, reports each result and keeps going after a failure. |
| Structured event streaming | `stream_task_events`. The Aureon route re-emits each event as `aureon.freefall.event/v1` (`{schema, seq, type, data}`). |

## Local safety (Freefall's controls always win)

- A device the **local user has locked** refuses every new session, authorization and task with
  `423 device_locked_locally`. Locking also stops the device's active sessions.
- The orchestrator has **no unlock operation.** The only unlock is at the device, which is what the
  mock's local-lock hook simulates (a test checks that the client has no `unlock_device`).
- An emergency stop reports what it stopped. Freefall decides what stopping means; Aureon never
  forces a session to continue.
- Background work needs the background scope on the session. Freefall refuses it otherwise
  (`409 mode_forbids_background`).

## The mock

`python -m app.orchestrator.freefall.mock --issuer <ISSUER> --jwks-url <ISSUER>/jwks --test-hooks`

It enforces the rules Freefall must enforce:

- verifies each token with `app/orchestrator/tokens.verify`, the same code Aureon uses;
- checks each operation's scope (`403 insufficient_scope`);
- refuses a reused token on writes (`401 replayed`);
- makes devices, sessions and tasks visible only to their owner (`403 not_owner`);
- pairing codes are single-use and expire after 10 minutes;
- honours the local lock, and stops sessions when the device is locked;
- sends task events as SSE and keeps idempotent submissions.

**Test hooks** (`--test-hooks`, never in production): `POST /mock/pairings` (starts a pairing as the
local user), `POST /mock/devices/{id}/local-lock` (locks or unlocks at the device),
`POST /mock/tasks/{id}/complete`. Without `--test-hooks` these routes do not exist.

The mock does not run a screen, does not move a mouse, and does not reach a real computer.

## Gaps this design leaves open

1. **Revocation has to be shared.** Aureon revokes tokens in its own store. Freefall only sees a
   revocation if it reads the same store (the same Redis) or a revocation feed Aureon publishes.
   Without that, a revoked token keeps working at Freefall for up to its 120-second lifetime. The
   test `test_without_a_shared_store_a_revoked_token_lives_until_it_expires` documents this window.
   Freefall must choose one of the two options; the other limits here are small enough to accept.
2. **Freefall has no global emergency stop.** The per-session loop is correct but takes one call per
   session. For a large number of sessions, Freefall should add one endpoint.
3. **Screen observation is missing** from the contract.
4. **Device-initiated pairing.** Pairing starts on the device, which is Freefall's side. Aureon only
   approves. The brief's flow ("take over my office computer") needs Freefall to create the pending
   pairing and report it, which the contract does not yet describe.
5. **Event stream reconnection.** `Last-Event-ID` is not part of the contract. A client that drops
   the stream must re-read the task status and resume from the last `seq` it saw.
6. **Versioning.** The contract carries no version negotiation. The mock reports `mock-0.1.0`.
   The real service should report its contract version in `/v1/capabilities`.
7. **No retries in the adapter.** A failed write is not retried automatically, because a retry can
   repeat an action. Only `submit_task` is idempotent (through `Idempotency-Key`). Callers that retry
   a write must reuse the same key.

## Operations checklist (for the real deployment, not done here)

- [ ] Freefall verifies Aureon tokens (docs/41 rules), including a shared or fed revocation check.
- [ ] Freefall confirms the bodies in this document, or proposes its own, which is then recorded here.
- [ ] `FREEFALL_BASE_URL` points at a service inside the private network, behind TLS.
- [ ] A health check passes against the real service, not the mock (`GET /api/v1/orchestrator/freefall/health`).
- [ ] The real service's `capabilities` is compared with the mock's `CAPABILITIES`, and any gap is written down.
