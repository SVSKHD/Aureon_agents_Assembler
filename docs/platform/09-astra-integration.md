# 09 — Astra integration plan

Frontend: ASTRA-FRONTEND `dev02` (live checkout `/srv/projects/ASTRA-FRONTEND-dev02`, auto-deployed by
`aureon-deploy.timer` via drop-in `FRONTEND_BRANCH=dev02`). `/srv/projects/ASTRA-FRONTEND` is the retired dev01 tree.

## 1. Reusable pieces (VERIFIED)
| Piece | Path |
|---|---|
| Navigation: 5 tabs + dialog stack, **no router** | `src/stores/ui.ts:6,29-39`, `src/components/shell/DialogHost.vue` |
| Pinia stores | `src/stores/*` (aureon, workspace, workspaceSync, auth, connection, theme, ui, deploys), `src/features/*/store.ts` |
| Typed client (openapi-fetch), `must`, `ApiError`, mock/live switch | `src/api/client.ts`; contract `src/api/openapi.json`, `schema.d.ts` (`npm run api:gen`) |
| Live/mock service adapters | `src/services/*.ts` |
| SSE approvals stream; fetch-body chat stream; polling | `src/stores/aureon.ts:163`, `src/services/aiChat.ts:118` |
| UI primitives (Liquid Glass): GlassDialog (phone bottom sheet), ScrollArea, SegmentedControl, SwitchToggle, MenuSelect, CheckBox, SwipeRow, SheetGrip, LiquidIndicator, AIActivityBubble, SandboxFrame; gallery `/ui` | `src/components/ui/`, `features/uikit/UiKitPage.vue` |
| Themes: 29 presets ("glass" = Liquid Glass), engine, Tailwind→CSS vars | `src/theme/themes.ts:52`, `src/theme/engine.ts`, `tailwind.config.ts`, `src/styles/main.css` |
| Artifact renderer registry + sandboxed iframe (scripts, no same-origin, no-network CSP) | `src/features/artifacts/registry.ts`, `components/ui/SandboxFrame.vue:56`, `features/chat/ArtifactWorkspace.vue` |
| Approvals inbox + re-auth | `features/v4/InboxDialog.vue`, `features/integrations/ApproveForm.vue`, `ReauthDialog.vue` |
| Activity views | `features/chat/ActivityPanel.vue`, `features/timeline/ActivityView.vue` |
| Charts | **none** (mermaid, katex only; orchestration graph = hand SVG) |
| Mobile | `ui.mobile` < 720 px (`ui.ts:92`), sheet drag `interaction/sheetDrag.ts` |

## 2. Phase 1 integrity fixes — branch `fix/phase1-integrity`, commit `b861137` (local, not pushed)
| Issue | Fix | Evidence |
|---|---|---|
| Orchestration graph used hard-coded sample ids and always-`ok` system nodes | `src/features/v4/orchGraph.ts:54 buildGraph()` builds nodes only from `/api/agents`, `/api/health/ready`, `claude_api` integration check; approval engine & vault shown `unknown` (no backend health); edges only from scheduler jobs and pending Claude approvals | `OrchestrationDialog.vue`, test `orchGraph.test.ts` |
| Claude-tool approval shown `executed` on any 2xx | `approvals.ts:60 engineOutcome`, `:68 aiOutcome` report backend outcome; unknown statuses → `unconfirmed` (never shown as done); branch delete keeps `unconfirmed` open | `approvalOutcome.test.ts`, `branchBulk.test.ts` |
| Agent activity from browser `ws.log`; 1 s tick faked progress and "finished · Completed" | Activity reads `GET /api/v1/audit/events` (agent_* / scheduled_job_*), admin-only message for others; fake tick removed in live mode (`integrations/store.ts:81`) | `agentActivity.test.ts`, `agentTick.test.ts` |
| OpenAPI dev01-era | regenerated from backend 01ee9ae (284 → 341 paths, none removed); `SessionOut` rename fixed `services/auth.ts:6` | `vue-tsc` pass |

Tests (Node 22, `node:22-bookworm`, `--network none`): before vitest 40 files 224/224; after 44 files **236/236**;
`vue-tsc` pass; `vite build` OK. Host Node 26 breaks 22 tests (jsdom `localStorage`) before and after → pin Node 22 in CI.
The main Timeline tab still uses `ws.log`; it is the user's own activity journal (persisted to workspace docs), not
execution records — label it "your activity" in Phase 6.

## 3. Missing integrations (VERIFIED: backend has it, FE doesn't use it)
`/api/ai/usage`; `/api/v1/orchestrator/tasks*` (untyped `dict[str, Any]` responses — add response models in Phase 2);
`/api/trading/backtests*`, `/strategies*`, `/candles*`, `/indicators*`, `/mt5/dataset/crosses`, `/screener/*`;
`/api/trading/agents*`; `/api/v1/approvals/{id}/events`; `/api/v1/devops/events|feed|stream`.
Missing in backend: unified execution-events feed, orch task event stream, per-agent AI usage, approval-engine/vault
health, datasets API, `/api/v1/writing/config` (called by FE, absent in backend).

## 4. Agent Studio (PROPOSED, Phase 6; observatory & approvals first, builder last)
Navigation: add `vue-router` with a `/studio/*` full-screen area (dialogs max ~1000 px are too small), keeping tabs for
existing surfaces; deep links from Discord approval notices.
| View | Backend source | New FE deps |
|---|---|---|
| Agent Dashboard | `/api/v1/orchestrator/agents` + heartbeat | — |
| Visual Workflow Builder | `/api/v1/workflows*`, `/plugins`, `/builder/compose` | `@vue-flow/core` |
| Plugin Library | `/api/v1/plugins*` | code viewer (Shiki, lazy) |
| Agent Observatory | `/api/v1/observatory/*` (SSE) | `@vue-flow/core` (read-only DAG) |
| AI Control Center | budgets, `/ai/summary`, replacement candidates, kill switches (flags) | chart lib |
| Approval Center | existing `/api/v1/approvals*` + events | reuse InboxDialog parts |
| Execution History | `/observatory/runs` | data grid (TanStack Table) |
| Data Hub | `/research/datasets*`, artifacts | upload (existing XHR upload) |
| Research Workspace | backtests, replay, reviews | `lightweight-charts` |
| Token & Cost Analytics | `/api/ai/usage`, `/ai/summary` | chart lib (follow dataviz skill rules) |
| Scheduler | `/api/scheduler/jobs` + workflow cron triggers | cron editor (croniter validation server-side) |
| Chat & voice initiation | existing chat/voice (`/api/v1/voice/transcribe`) → `/builder/compose` / run | — |

Design: reuse Liquid Glass tokens and primitives only; no new visual language. Desktop: three-pane (list / canvas /
inspector). Mobile (< 720 px): list → detail stack with GlassDialog bottom sheets; DAG becomes a vertical step list;
inspector as sheet. Status chips render only API states; missing → "unknown".

## 5. Skills available for this work (VERIFIED in session skill list)
`frontend-design:frontend-design`, `hallmark` (new pages only, never existing designs unless named), `anthropic-skills:premium-interface-motion`,
`anthropic-skills:unslop` (audit), `dataviz` (charts), `run` (launch & screenshot), `code-review`, `security-review`,
`simplify`, `anthropic-skills:project-memory`. Playwright + Chromium are installed in this environment for e2e and screenshots.
