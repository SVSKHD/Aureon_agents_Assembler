# Aureon Assembler — central orchestration progress

Branch: `claude/optimistic-babbage-7cmad5`. Freefall is developed in a separate repository and is
not modified here. Production is not touched. Each completed phase is a separate commit.

## Phase status

| Phase | Status | Commit | Notes |
|---|---|---|---|
| 1 Architecture audit | Done | see git log | `docs/40-orchestration-audit.md` |
| 2 Identity and agent contracts | Done | see git log | EdDSA access tokens, JWKS, scopes, revocation, replay; `docs/41-identity-contract.md`. No refresh tokens yet (see doc) |
| 3 Agent registry and health | Done | see git log | Typed manifests, REST and internal adapters, WebSocket/MCP declared (`unknown`); `docs/42-agent-registry.md` |
| 4 Persistent task orchestration | **Done (v1)** | see git log | `orch` schema, lease worker, approval gates, cancel/pause, recovery; Freefall actions only; `docs/45` section 12 |
| 5 Freefall adapter and mock | Done (mock only) | see git log | Typed client, admin routes, labelled MOCK; `docs/43-freefall-adapter.md`. Not connected to real Freefall |
| 6 Voice and Sound Studio interfaces | Done (interfaces only) | see git log | Languages te/en/hi, provider interfaces, Gemini Live blocked, licence rule, Reel plans, FFmpeg argv; `docs/44-voice-sound-interfaces.md` |
| 7 Gemini usage and quota | **Deferred** | — | Blocked by the Gemini decision (below) |
| 8 SPASTA API contracts | **Deferred** | — | Written after registry and task shapes are stable |
| 9 Security and regression | Ongoing | — | Full suite run before each commit |
| Music | **Done (not deployed)** | see git log | Library, providers, analysis, recommendations, renders, worker; `docs/46-music.md`, `docs/47-aquakart-music-integration.md`. 0 tracks imported (needs an administrator) |
| AI workspace | **Done (branch `claude/ai-workspace`, not deployed)** | see git log | Gemini/OpenAI text providers, Compare, cancel, fork, correct/extract, artifacts, transcription route; migration 0039; `docs/48-ai-workspace-api.md` |
| Fitness | **Done (branch `claude/fitness`, not deployed)** | see git log | `/api/v1/fitness` + Fitness Agent (six gated workflows), catalogue metadata (free-exercise-db, data only), migration 0040; `docs/49-fitness.md` |
| Places to Visit | **Done (branch `claude/places`, not deployed)** | see git log | `/api/v1/places`, `/api/v1/trips`, Trip Assistant (2 Python-only + 10 gated AI actions), Google / OSM providers, migration 0045; `docs/50-places.md` |

## Test results

- After Phase 2: 1444 passed, 481 skipped, 2 failed (the same two environmental failures). New: 47 identity tests.
- After Phase 3: 39 registry tests added, all passing; route-auth and UI-manifest invariants pass.
- After Phase 5: 1537 passed (+45 Freefall contract, +9 Freefall route tests). Same 2 environmental failures.
- AI workspace (2026-12-22): `make test-db` in two halves: 1113 passed, 1 skipped, 4 failed + 1353 passed,
  1 skipped (2466 passed). Failures: the 2 environmental `test_prod_hardening` ones, plus
  `test_health::test_readiness_reports_each_failure` and
  `test_mt5_records_db::test_retention_purge_only_when_configured`, which fail on main too.
  `pytest -q` without a database: 1901 passed, 569 skipped, the same 2 environmental failures.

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

1. **Gemini.** Decided by the owner on 2026-12-22 (D-48-1): Gemini and OpenAI are text-only
   chat providers; agents, tools and reasoning stay on Claude. Gemini Live (voice) and Phase 7
   quota work still need their own decision.
2. **Task engine (Phase 4).** Decided on the recommended defaults (`docs/45` section 9),
   built as v1. Open follow-ups: cron recurrence, parallel steps, and user-scope actions (today
   only admins can create tasks).
3. **OIDC.** Whether Aureon should become an OIDC provider for SPASTA or only issue its own
   scoped agent tokens. This work implements the second.

## Open blockers

- The real Freefall server is not available. Freefall code is tested only against the mock, and
  nothing here claims production connectivity.
- No external IdP is configured.
