# Aureon Dynamic Agent Framework — planning set (Phase 1)

Branch `docs/dynamic-agents-phase1` (worktree `/home/svskhd8/work/aureon-phase1-docs`), based on `main` @ 01ee9ae.
Frontend references are to ASTRA-FRONTEND `dev02` @ f12afea. Date 2026-12-22.

> **Core principle.** AI builds capabilities. Python executes capabilities. Humans control capabilities.
> Registered deterministic workflows run with zero LLM calls. AI is asked to create a new capability only when
> no registered capability satisfies the requirement, and only behind the sandbox and an approval.

## Evidence labels (used in every document)
| Label | Meaning |
|---|---|
| **VERIFIED** | Read in code at the cited `path:line`, or observed on the server (read-only query, `docker ps`, systemd) on 2026-12-22 |
| **INFERRED** | Follows from verified facts, not directly observed |
| **PROPOSED** | Architecture or change that does not exist yet |

Backend paths are relative to the repo root (`/opt/private-ai/aureon` → symlink to `/srv/projects/Aureon_agents_Assembler`).
Frontend paths start with `src/` (ASTRA-FRONTEND).

## Documents
| # | Document | Covers |
|---|---|---|
| 01 | [Repository audit](01-repository-audit.md) | repo/infra state, verified issues, consolidation audit (duplicates), stabilization changes |
| 02 | [Capability matrix](02-capability-matrix.md) | existing capability matrix, shared plugin matrix, future-agent capability mapping |
| 03 | [Dynamic agent architecture](03-dynamic-agent-architecture.md) | plugin registry, typed contracts, discovery, workflow builder & compiler, runtime |
| 04 | [Workflow engine specification](04-workflow-engine-spec.md) | extension of `orch.*`: versions, DAG, parallel, conditions, checkpoints, retries, approvals, recovery |
| 05 | [Agent Observatory specification](05-agent-observatory-spec.md) | traces/spans, AI attribution, cost, resource usage, UI |
| 06 | [AI dependency reduction](06-ai-dependency-reduction.md) | operation signatures, replacement candidates, metrics |
| 07 | [Security & sandbox architecture](07-security-sandbox.md) | isolation comparison, sandbox design, plugin validation, revocation |
| 08 | [Database & API design](08-database-and-api.md) | all proposed migrations and routes |
| 09 | [Astra integration plan](09-astra-integration.md) | frontend reuse, integrity fixes, Studio views, responsive design |
| 10 | [Backtesting framework](10-backtesting-framework.md) | datasets, detectors, walk-forward/holdout, Sonnet review |
| 11 | [Eight-phase roadmap](11-roadmap.md) | per-phase scope, changes, migrations, tests, deploy, rollback |
| 12 | [Testing & acceptance](12-testing-acceptance.md) | test strategy, gates, acceptance criteria |

## Phase 2 documents (branch `feat/phase2-plugin-registry`)
Written from the code; every claim cites `path:line`. Planning docs 03, 05 and 08 carry a short "Phase 2 status" section.

| Document | Covers |
|---|---|
| [PLUGIN_CONTRACT](PLUGIN_CONTRACT.md) | plugin identity, execution and security declaration, lifecycle, provenance, creation methods |
| [SHARED_CAPABILITY_CATALOG](SHARED_CAPABILITY_CATALOG.md) | generated list of built-in plugins and future contracts (test-checked) |
| [PLUGIN_REGISTRY](PLUGIN_REGISTRY.md) | `plugins.*` tables, startup sync, lifecycle, eligibility, exact-version resolution, discovery, usage SQL, retention, integration with existing registries |
| [EXECUTION_CONTRACT](EXECUTION_CONTRACT.md) | request/result, executor pipeline, refs, errors and retries, idempotency, timeouts, lease recovery, in-process limits |
| [EXECUTION_TRACING](EXECUTION_TRACING.md) | request → run → step → execution → AI call → artifact chain, orch event fields, durability, redaction, observatory API |
| [AI_INVOCATION_ATTRIBUTION](AI_INVOCATION_ATTRIBUTION.md) | `ai.usage` attribution columns, providers, known/unknown tokens and cost, call-site purposes, metrics |
| [PHASE_2_IMPLEMENTATION_REPORT](PHASE_2_IMPLEMENTATION_REPORT.md) | summary, reuse, files, migrations, endpoints, debt |
| [ZERO_TOKEN_EXECUTION_REPORT](ZERO_TOKEN_EXECUTION_REPORT.md) | demo runs with 0 model calls, reuse evidence |
| [PHASE_2_TEST_REPORT](PHASE_2_TEST_REPORT.md) | baseline vs Phase 2 suites, security, migrations, frontend |
| [PHASE_2_ACCEPTANCE_MATRIX](PHASE_2_ACCEPTANCE_MATRIX.md) | 16 criteria vs evidence |
| [PHASE_3_HANDOVER](PHASE_3_HANDOVER.md) | what Phase 3 consumes, constraints, open items |

Existing docs are referenced, not repeated: `docs/23-approval-engine.md`, `docs/40-orchestration-audit.md`,
`docs/42-agent-registry.md`, `docs/45-task-engine-design.md`, `docs/13-research-agents.md`, `docs/deploy-automation.md`.
The Phase 0 audit (`/home/svskhd8/aureon-dynamic-agents/PHASE0_AUDIT.md`) is superseded by 01 + 02.
Ops runbook for the stabilization fixes: `docs/ops/phase1-stabilization-runbook.md` on branch `fix/phase1-stabilization`.
