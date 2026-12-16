# Aureon Assembler — central orchestration progress

Branch: `claude/optimistic-babbage-7cmad5`. Freefall is developed in a separate repository and is
not modified here. Production is not touched. Each completed phase is a separate commit.

## Phase status

| Phase | Status | Commit | Notes |
|---|---|---|---|
| 1 Architecture audit | Done | see git log | `docs/40-orchestration-audit.md` |
| 2 Identity and agent contracts | Done | see git log | EdDSA access tokens, JWKS, scopes, revocation, replay; `docs/41-identity-contract.md`. No refresh tokens yet (see doc) |
| 3 Agent registry and health | Done | see git log | Typed manifests, REST and internal adapters, WebSocket/MCP declared (`unknown`); `docs/42-agent-registry.md` |
| 4 Persistent task orchestration | **Design written, not built** | — | `docs/45-task-engine-design.md`; awaiting owner decisions 1–5 in that doc |
| 5 Freefall adapter and mock | Done (mock only) | see git log | Typed client, admin routes, labelled MOCK; `docs/43-freefall-adapter.md`. Not connected to real Freefall |
| 6 Voice and Sound Studio interfaces | Done (interfaces only) | see git log | Languages te/en/hi, provider interfaces, Gemini Live blocked, licence rule, Reel plans, FFmpeg argv; `docs/44-voice-sound-interfaces.md` |
| 7 Gemini usage and quota | **Deferred** | — | Blocked by the Gemini decision (below) |
| 8 SPASTA API contracts | **Deferred** | — | Written after registry and task shapes are stable |
| 9 Security and regression | Ongoing | — | Full suite run before each commit |

## Test results

- After Phase 2: 1444 passed, 481 skipped, 2 failed (the same two environmental failures). New: 47 identity tests.
- After Phase 3: 39 registry tests added, all passing; route-auth and UI-manifest invariants pass.
- After Phase 5: 1537 passed (+45 Freefall contract, +9 Freefall route tests). Same 2 environmental failures.

## Test baseline

- Before any change: `pytest -q` → 1397 passed, 481 skipped (DB tests need `TEST_DATABASE_URL`),
  2 failed. The failures are environmental: `tests/test_prod_hardening.py` runs the interpreter as
  uid 65534, which cannot execute a venv created under `/tmp/claude-0`.

## Findings from the Freefall work

- **Revocation does not cross services by itself.** Freefall must read Aureon's revocation store
  or feed. Until it does, a revoked token works for up to 120 s. Recorded in docs/43 gap 1.
- **Freefall's contract has no global emergency stop, no screen observation, and no device-initiated
  pairing.** Aureon's emergency stop loops over sessions. Screen observation returns 501. Pairing
  starts at the device, which the contract does not describe yet.
- **The request and response bodies are Aureon's proposal.** Freefall must confirm them.

## Decisions needed from the owner

1. **Gemini.** The brief says to use "the existing Gemini provider architecture" as the reasoning
   layer. `docs/26-ai-providers.md` says Gemini was removed on 2026-11-12 and the stack is
   Claude-only. This work uses the Claude gateway. To restore Gemini, the owner must reverse
   that decision explicitly.
2. **Task engine (Phase 4).** Recommended in `docs/45`: a new `orch` schema (tasks, steps,
   events) with a Postgres lease worker. `agents.scheduled_jobs` stays for system cron jobs. Decide
   the five points in `docs/45` section 9 before the schema is written.
3. **OIDC.** Whether Aureon should become an OIDC provider for SPASTA or only issue its own
   scoped agent tokens. This work implements the second.

## Open blockers

- The real Freefall server is not available. Freefall code is tested only against the mock, and
  nothing here claims production connectivity.
- No external IdP is configured.
