# Phase 4 implementation report: Dynamic AI Agent Builder

> **Renumbered 2026-12-25:** Learning Studio (PR #95) merged migration `0051` into `main` first, so the builder migration is now **`0052`** (down_revision `0051`; budget CHECK keeps `learning`; `roles.sql` lists `learning` and `builder`). Commit-table and test-history rows below that say 0051 describe the branch before that renumbering.

> "AI designs. Python executes. Humans control."

| | |
|---|---|
| Status | **Implementation complete on feature branches; not merged, not deployed.** |
| Backend | `SVSKHD/Aureon_agents_Assembler`, branch `feat/phase4-agent-builder`, from `main` `c9c6beb` (migration head 0050) |
| Frontend | `SVSKHD/ASTRA-FRONTEND`, branch `feat/phase4-agent-builder`, from `dev02` `5135878` |
| Migration | `0051` (`alembic/versions/20261224_0051_builder.py`): schema `builder`, budget `builder`, two approval policies |
| Production | Untouched. No deploy, no merge, no credential or infrastructure change, no gVisor install, Places #89 not touched. |

Companion documents (all in `docs/platform/`):
* ARCHITECTURE, CAPABILITY_RESOLVER and PLUGIN_GENERATION;
* SECURITY_REPORT, AI_USAGE_REPORT and TEST_REPORT;
* ACCEPTANCE_MATRIX, DEPLOYMENT_RUNBOOK and PHASE_5_HANDOVER.

## 1. Branches and commits

### Backend `feat/phase4-agent-builder` (first-parent history)

| Commit | What |
|---|---|
| `b845628` | Contracts: builder settings, shared shapes, schema `builder` (migration 0051) |
| `fe7dd9e` | Budget docstring wrap (lint only) |
| `00facba` | Contracts: the builder AI protocol and a scripted fake |
| `2ce29e5` | API request/response schemas |
| `45f4958` | `roles.sql` grants for `builder`; 0051 rollback and role tests |
| `a3890ea` | Merge workstream F, AI optimisation (`p4/ai`) |
| `cb768dc` | Merge workstream C, plugin generator (`p4/generator`) |
| `6b9fe94` | Invalid-output attempts carry their tokens; examples expect the exact output |
| `c0ee6f8` | `builder.write_requests` (Idempotency-Key of every builder write) |
| `a7ae12e` | Merge workstream D, static validation (`p4/static`) |
| `ec859df` | Generator prompt and schemas aligned with static validation; bounded typed maps |
| `415c412` | Merge workstream E, lifecycle (`p4/lifecycle`) |
| `40a2541` | A static report is set once (0051 trigger) |
| `693fe0c` | Merge workstream A, resolver (`p4/resolver`) |
| `e0ea163` | Merge workstream B, composer and designer (`p4/composer`) |
| `dcc0e3d` | Integration: `app/builder/service.py`, `/api/v1/builder`, demos A–G over HTTP |
| `3aafa8c` | `Builder*` schema names (the OpenAPI change stays additive) |
| `26cc168` | Docs: architecture, resolver, plugin generation, AI usage, runbook |
| `684448f` | Merge workstream H, independent security review tests (`p4/audit` `8cdd4c9`) |
| `b0e220a` | Fixes for security findings F1–F6 |
| `3f53699` | Docs: mapping scope, neutral ids, the `ai_calls` link column |
| `19e99ba`, `e137153` | Docs: security report, implementation report, Phase 5 handover |
| `246be00` | 0051 leaves the `plugin.version` policy as Phase 3 has it (a regression found by the full suite) |
| `654b883` | The 0051 rollback keep pins nothing outside the keep (a regression found by the full suite) |
| `49a2b4b` | Docs: the rollback keep and its external foreign keys. **Code head; the final full regression ran here.** |
| (this commit) | Docs: test report, acceptance matrix |

Size: 49 files, +17.6k lines (app 20 files +9.95k; tests 17 files +5.89k; the rest docs,
migration and roles).

### Frontend `feat/phase4-agent-builder`

| Commit | What |
|---|---|
| `2f677d0` | Regenerated `src/api/openapi.json` and `schema.d.ts` with the 14 builder routes (additive against dev02) |
| `bdc8818` | Agent Builder workspace (workstream G): service, mock, store, six panes, tests, mock-mode screenshots |
| `f000054` | Screenshots against a local feature-branch API (real data, not production) |

### Workstream worktrees (local, merged into the feature branch)

| Worktree | Workstream |
|---|---|
| `aureon-p4-resolver` | A |
| `aureon-p4-composer` | B |
| `aureon-p4-generator` | C |
| `aureon-p4-static` | D |
| `aureon-p4-lifecycle` | E |
| `aureon-p4-ai` | F |
| `astra-phase4` | G |
| `aureon-p4-audit` | H |

`git stash` was never used in these worktrees. The production stash is intact.

## 2. Architecture decisions

1. **Deterministic first.** The resolver (A) is pure Python over a reviewed vocabulary:
   * known patterns, the plugin catalogue (Phase 3 `discovery`) and published-workflow mappings;
   * no free-form natural-language understanding is claimed;
   * AI is proposed only for an explicit reason: `novel_composition`, `plugin_generation`, or an
     ambiguous requirement.
2. **Declarative proposals only.**
   * Composed (B) and AI-designed (B, via F) workflows are v2 `WorkflowDefinition` JSON. They are
     validated by the Phase 3 compiler (`compile_v2`), plus a builder policy: Python-only, bounded
     steps, no network, no side effects beyond artifacts, pinned versions.
   * The model never writes orchestration code.
3. **Generated plugins are data.**
   * The generator (C) produces a package: code, manifest, schemas, tests, docs, provenance,
     checksum and model/token attribution.
   * It is stored as owner-scoped rows. Static validation (D) parses the stored bytes and never
     imports or runs them.
   * Registration creates a Phase 3 registry `draft`. Activation needs sandbox evidence, which
     cannot exist without gVisor.
4. **One approval system.**
   * Workflows go through Phase 3's `ApprovalGate` with the new kind `builder.workflow`; generated
     plugins use the existing `plugin.version` lifecycle.
   * Approval binds the definition/plan sha, pins, permissions and side effects (workflows), or the
     bundle checksum and static evidence (plugins). Drift invalidates it.
   * Migration 0051 adds a policy for `builder.workflow` only: one approver, not the requester,
     with fresh re-authentication. The insert is `ON CONFLICT DO NOTHING`, and a downgrade
     removes only the rows marked `[phase4:0051]`.
   * `plugin.version` is left as Phase 3 resolves it (the `*` fallback: re-auth, self-approval
     allowed). A first draft of 0051 also added a strict `plugin.version` row. The full
     regression caught that this changes Phase 3 imports (`test_lifecycle_api_db`), so it was
     removed. A stricter policy for generated plugins is an owner decision before activation.
5. **AI through the existing gateway only.**
   * `BuilderAi` wraps `ClaudeGateway` under its own `builder` budget and `ai_purpose`.
   * Gate order: request off → builder AI disabled → paused → not configured → budget → daily
     limit.
   * Every attempt, including blocked and invalid ones, is a `builder.ai_calls` row with
     provider, requested and actual model, purpose, requirement/proposal ids, reason, tokens,
     cost or unknown, duration, attempt and result.
   * No provider switch: the Anthropic key is rejected, so tests use a controlled fake.
6. **Reuse at zero tokens.**
   * Publishing records a requirement mapping. The next requirement with the same normalised
     key (values and file contents do not change the key) resolves to the published workflow,
     and `mode=ai` is then refused with `ai_not_needed`.
   * Mappings are the owner's own (F6).
   * Definitions are reused; business data is not (the run inputs are new each time).
7. **Idempotent writes.** Every builder POST takes an `Idempotency-Key`:
   * same key and same body: the stored result is replayed;
   * another body: `409 idempotency_key_reused`.
8. **No new navigation tab.** The workspace is a dialog, opened from:
   * the header "More" menu;
   * `/builder` in the command bar;
   * `?view=builder`;
   * `openBuilder()`.

   The six tabs are unchanged.
9. **Dark by default.** `BUILDER_ENABLED=false` and `BUILDER_AI_ENABLED=false`, and the builder
   budget is $0. With the builder off, every route but `/status` answers
   `503 builder_disabled`.

## 3. Components reused vs added

**Reused (not duplicated):**
* Plugin `discovery`;
* `workflows.compile_v2`, `create_version`, `start_run`, `validate_definition` and `get_version`;
* `registry.import_bundle`, `validate` and `request_approval`;
* `ApprovalGate`;
* `ClaudeGateway`, `ai_purpose`, `forbid_model_calls` and `ai_usage_for`;
* the Phase 3 validation `scan_source` (run inside D, unchanged);
* the closure and catalogue lock (unchanged);
* the Phase 3 runtime for runs;
* the Astra `GlassDialog`, the roving-tab directive and the aureon adapter.

**Added:**

| Area | Files |
|---|---|
| Shared | `app/builder/{settings,contracts,ai_types}.py` |
| Workstreams A–F | `resolver.py`, `vocabulary.py`, `composer.py`, `designer.py`, `generator.py`, `static_validation.py`, `lifecycle.py`, `ai.py` |
| Integration | `service.py` |
| API | `app/api/v1/builder.py`, `app/schemas/builder.py` |
| Models | `app/models/builder.py` |
| Database | migration 0051; `roles.sql` §4c |
| Astra | `src/features/builder/*`, `src/services/builder*.ts` |

## 4. Database

Migration **0051** (`down_revision` 0050):

* **Tables.** Schema `builder` with 6 tables:
  * `requirements`;
  * `workflow_proposals` and `plugin_proposals` (immutable content, revisions as rows, the
    static report and generated artifacts set once);
  * `ai_calls` (append-only, except the one-time proposal link, F1);
  * `requirement_mappings`;
  * `write_requests`.
* **Budget.** The `ai.usage` budget check is widened with `builder`.
* **Policies.** One approval policy, `builder.workflow` (§2.4).
* **Grants** (migration and `roles.sql` §4c):
  * app role: SELECT and INSERT everywhere, UPDATE on proposals only (a trigger guards content),
    plus `UPDATE (workflow_proposal_id)` on `ai_calls`;
  * no DELETE or TRUNCATE (a user's rows go by `ON DELETE CASCADE`);
  * read-only role: SELECT.
* **Rollback keep.** A downgrade with data moves the tables and their trigger function into
  `aureon_rollback_kept`; the next upgrade restores them byte for byte (md5-tested). The 7
  foreign keys that leave `builder` are recorded and dropped on keep and re-added on restore:
  kept data pins nothing, so a further downgrade (down to base) still works. The full
  regression caught a first version that kept the keys. A downgrade with no data drops
  cleanly. This is the Phase 3 rollback protection, kept.
* **Checksums.** No deployed plugin checksum or closure is rewritten: `closure --check` passes
  and the catalogue lock is unchanged.

## 5. API (`/api/v1/builder`, authenticated, owner-scoped, CSRF on writes)

| Method | Path | Notes |
|---|---|---|
| GET | `/status` | Enabled, AI state, budget and spend (unknown → null), sandbox availability |
| GET | `/capabilities` | Deterministic preview, nothing stored |
| POST/GET | `/requirements` | Resolve and store / list your own |
| GET | `/requirements/{id}` | |
| POST | `/requirements/{id}/proposals` | `mode`: `reuse`, `compose` or `ai` |
| GET | `/proposals/{id}` | |
| POST | `/proposals/{id}/revisions` | Edit by definition or patch; the result is a new immutable revision |
| POST | `/proposals/{id}/submit` | Request approval through `ApprovalGate` |
| POST | `/requirements/{id}/gaps/{gap}/spec` | Capability spec (no AI); duplicates found by spec sha |
| POST | `/plugin-proposals/{id}/generate` | AI generation, then static validation of the stored bytes |
| GET | `/plugin-proposals/{id}` | Source, tests, manifest, static report, stage, blocked reasons |
| POST | `/plugin-proposals/{id}/register` | Admin only. Fresh re-validation, then a registry draft. |
| GET | `/usage` | Creation vs execution tokens and cost, kept apart |

OpenAPI and frontend types were regenerated; the diff against dev02 is additive only (`Builder*`
schema names, so existing schema names are not renamed). The routes are covered by
`test_route_auth` and `test_ui_manifest`.

## 6. Operation-level responsibility matrix

This matrix is the basis for the Phase 5 Agent Observatory.

| # | Operation | Python | AI | Why AI (when used) | User can disable AI | User intervention | Approval | Becomes reusable | Tokens on repeat |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Normalise requirement and extract parameters | ✔ `resolver.extract_params`, `requirement_key` | — | — | n/a | Edit text and parameters | — | Requirement key | 0 |
| 2 | Capability discovery (vocabulary, patterns, catalogue, mappings) | ✔ `resolver.resolve` over `discovery` | — | — | n/a | Pick a matched workflow | — | — | 0 |
| 3 | Decide whether AI is needed | ✔ `resolver` (reasons: `novel_composition`, `plugin_generation`) | — | — | Per request (`ai_mode=off`), per server (`BUILDER_AI_ENABLED`), budget $0 | See the reasons before any call | — | — | 0 |
| 4 | Reuse an approved workflow | ✔ `validate_definition` + Phase 3 runtime | — | — | n/a | Supply parameters, start the run | Already approved | — | **0** |
| 5 | Compose from existing plugins | ✔ `composer.compose_plan` (deterministic DAG, schema-checked) | — | — | n/a | Edit the proposal (definition or patch) | Publish needs `builder.workflow` approval | Published workflow version + owner mapping | **0** |
| 6 | Design a novel workflow | ✔ prompt build, minimal context, JSON validation, compile, policy, bounded retries | ✔ `workflow_generation` | No vocabulary pattern or composition covers the requirement | Yes (3 levels, as in row 3) | Review and edit the proposal; resubmit | `builder.workflow` (another person, re-auth) | Published workflow + owner mapping; identical repeats reuse it | **0** after publish (`ai_not_needed`) |
| 7 | Capability spec for a gap | ✔ `generator.spec_for_gap` (deterministic, duplicate check by sha) | — | — | n/a | Edit name, description, criteria, examples, limits | — | Spec (duplicates return the existing one) | 0 |
| 8 | Generate plugin code | ✔ package assembly, checksum, provenance | ✔ `plugin_generation` | No plugin implements the capability | Yes (3 levels) | Inspect source, tests, manifest; regenerate (new revision) | — | Draft package | 0 for the same spec (duplicate prevention) |
| 9 | Static validation | ✔ `static_validation.validate_package` (12 checks covering the 13 required areas; stored bytes) | — | — | n/a | Read the report | — | Report (set once) | 0 |
| 10 | Register as a draft | ✔ re-validation, `lifecycle.register_plugin_draft` | — | — | n/a | Admin action | Admin only | Registry draft (inactive) | 0 |
| 11 | Sandbox validation | **Blocked**: gVisor not installed | — | — | n/a | Shown as `sandbox_validation_pending` | — | — | — |
| 12 | Approve and activate a generated plugin | **Blocked** (needs row 11) | — | — | n/a | — | `plugin.version` (today the `*` fallback; a stricter policy is an owner decision before activation) | Would become an active capability | — |
| 13 | Run any builder workflow | ✔ Phase 3 runtime, Python-only plugins | — | — | n/a | Start, cancel, retry | Already approved | — | **0** (`execution_usage`) |
| 14 | Usage accounting | ✔ `ai_calls` + `ai.usage`, creation vs execution | — | — | n/a | AI use pane | — | — | 0 |

## 7. Capability reuse results (tests with the controlled fake provider; no real model)

| Demo | Result |
|---|---|
| A | Product comparison resolves `reuse_workflow` (`demo.products_parallel`), runs, 0 model calls |
| B | CSV/Excel → normalise → rank → report: composed by user a, approved by an admin (another person, password re-entered), published, rerun with different data at 0 tokens |
| AI-designed | 2 design attempts (fake: 1850/820 tokens), published. The identical repeat resolves `via=mapping`, and `mode=ai` is refused `ai_not_needed`. Rerun at 0 tokens. |
| C | Sentiment plugin: spec → generated (fake: 1200/2400 tokens) → `static_passed` → registered as a draft → `sandbox_validation_pending`. Execution and activation are blocked. |
| D | AI disabled: design and generate return `ai_refused`, with a `blocked` call row and 0 model calls |
| E | Fixture trading research composes from the research plugins. Order execution and broker gaps are refused (`generation_allowed=false`). No broker, no orders, no backtester. |
| F | Security refusals; see SECURITY_REPORT |
| G | Variations ("top 5 in shop_a.csv to EUR" / "top 10 in shop-b.csv to GBP") share one key and one workflow |

**Real AI calls made during Phase 4: 0.** The Anthropic credential is rejected, no provider was
switched, and no credential was configured. Details are in AI_USAGE_REPORT.

## 8. Astra screenshots

`ASTRA-FRONTEND` `docs/phase4-screenshots/`:

| Prefix | Source | Content |
|---|---|---|
| `mock-desktop-*.jpg`, `mock-mobile-*.jpg` | Mock adapter | Every pane, including a generated plugin, a registered draft, a run and AI use |
| `live-desktop-*.jpg`, `live-mobile-*.jpg` | Real feature-branch API on local scratch Postgres (not production) | Requirement; Demo A reuse (AI needed: no); discovery; Demo D gap with "AI is off for this request"; AI use pane with zeros from the API |

The live status bar reads:

> Builder AI: off on this server · AI budget $0.00 · spent unknown · Sandbox: not available ·
> Generated code: never executed

## 9. Security

Independent review H found 6 issues (2 medium, 4 low). All are fixed with tests; see
SECURITY_REPORT. The hard restrictions are unchanged:
* no gVisor;
* sandbox launcher disabled;
* untrusted execution disabled;
* no generated code executed or imported;
* no plugin activated.

## 10. Remaining limitations

* **Generated plugins cannot be executed, tested by execution, or activated** until gVisor is
  installed and validated (by design).
* **Real AI is unverified.** The provider credential is rejected and `AI_MODEL_PRICES` is empty,
  so real cost would be `unknown`.
* **Vocabulary-bound understanding.** Requirements outside it go to AI (or are refused when AI is
  off). This is stated, not hidden.
* **Open security items** (SECURITY_REPORT §3): a daily-limit race, a revision race, unclipped
  design parameters, the Phase 3 `scan_source` cookie gap.
* **UI gaps:**
  * no per-request approval link (the approvals inbox is linked);
  * no spec-override editor, and no whole-definition or step add/remove editor (the API supports
    definition and patch edits);
  * the deep-link Escape behaviour is shared with the runtime dialog. Opened by a deep link, the
    first Escape is ignored and the second closes it; opened from the menu, one Escape closes it.

## 11. Go/no-go

Evidence: TEST_REPORT and ACCEPTANCE_MATRIX.

| Decision | Recommendation |
|---|---|
| Phase 4 production deployment | **Go only as a dark launch, after the owner's separate approval**: merge, migrate 0051 and re-apply `roles.sql`, with `BUILDER_ENABLED=false` and `BUILDER_AI_ENABLED=false`. Then enable the builder (AI still off) for admins and validate the approval flow on production (runbook). Precondition: a full-dump backup (the scheduled `backup.sh` does not include `builder`, `orch`, `plugins` or `places`). |
| Real AI provider activation | **No-go** until there is a working credential (the Anthropic key is currently rejected), `AI_MODEL_PRICES` for the chosen model, a non-zero `BUILDER_AI_BUDGET_USD` approved by the owner, a real-provider smoke test under the app role, and the daily-limit race closed. |
| Generated Python execution | **No-go.** It needs gVisor installed and validated (separate approval), sandbox validation tests, and the Phase 3 `scan_source` cookie gap closed. |
| Generated plugin approval and activation | **No-go.** It depends on execution (sandbox evidence) and a production approval-flow validation. |
| Phase 5 development | **Go for design and local development of the Observatory** on top of this matrix and `builder.ai_calls`, after the owner approves Phase 5. It must not depend on real AI, sandbox execution or a Phase 4 production deploy. |
