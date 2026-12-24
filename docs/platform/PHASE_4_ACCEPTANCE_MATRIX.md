# Phase 4 acceptance matrix

Each criterion is judged at three levels, as the brief asks:

* **Implementation**: done on the feature branch with local evidence.
* **Deployment-ready**: can go to production (dark launch) once the owner approves.
* **Activation-ready**: generated plugins can be approved and activated.

Evidence marks: **L** = local test (pass); **M** = with a mock AI provider; **S** = static only
(no execution); **P** = production (none yet).

| # | Criterion | Implementation | Evidence | Deployment-ready | Activation-ready |
|---|---|---|---|---|---|
| 1 | Existing approved workflows can be discovered deterministically | ✅ | L: `test_builder_resolver_db` (demos A, E, G), `test_builder_api_db::test_demo_a…` (reuse, 0 model calls via `forbid_model_calls`); live UI check (Demo A, AI needed: no) | ✅ (dark launch) | n/a |
| 2 | Existing plugins can be dynamically composed | ✅ | L: `test_builder_composer_*`, `test_demo_b…` (compose → approve → publish → rerun with new data at 0 tokens) | ✅ | n/a |
| 3 | Novel requirements can produce valid workflow proposals | ✅ with AI; ⚠ real provider unverified | L+M: `test_an_ai_designed_workflow…` (design, compile, policy, approve, publish; the repeat is `ai_not_needed`); prompt injection gives an `invalid` proposal (H) | ⚠ only with AI off; real AI is a no-go (credential rejected, no prices, budget $0) | n/a |
| 4 | Missing capabilities can be identified | ✅ | L: resolver gaps (sentiment, trading execution, broker refused with `generation_allowed=false`); live UI check (Demo D gap) | ✅ | n/a |
| 5 | Generated Python plugins remain controlled draft artifacts | ✅ | L+M+S: `test_demo_c…` (generated → `static_passed` → registered `draft` → `sandbox_validation_pending`); owner-scoped rows; content set once (triggers); never imported or executed | ✅ (registration is admin-only; the builder stays off by default) | ❌ needs gVisor + sandbox evidence |
| 6 | Static validation and approval cannot be bypassed | ✅ after the H fixes | L+S: forged static report refused at register (fresh re-validation); set-once trigger; stale approval on drift; self-approval refused; policies need re-auth; F2/F3 bypasses closed; H's 25 audit tests pass | ✅ | ❌ (activation path blocked by design) |
| 7 | Deterministic workflows execute with zero AI tokens | ✅ | L: demos A, B and the AI-designed rerun with `forbid_model_calls` (count 0); `/usage` execution tokens 0 | ✅ | n/a |
| 8 | AI usage is fully attributable | ✅ (mock) | L+M: `builder.ai_calls` per attempt (blocked, invalid, ok) with provider, models, purpose, ids, reason, tokens, cost or unknown, duration, attempt; linked to proposals (the F1 fix works under the app role); creation vs execution kept apart | ✅ | n/a |
| 9 | Duplicate capability generation is prevented | ✅ | L: the spec sha returns the existing spec; F4 fixed (a registered draft no longer blocks others); duplicate designs reused at 0 tokens; requirement mappings (owner-scoped) | ✅ | n/a |
| 10 | Astra provides a functional builder workspace | ✅ (no new tab) | L: 538 frontend tests (`node:22`), `vue-tsc`, build; live real-API browser check on desktop and mobile; keyboard tabs. Gaps: no screen-reader pass; the deep-link Escape quirk is shared with runtime. | ✅ after the frontend merge (dev02) with the backend | n/a |
| 11 | Existing Phase 1–3 functionality remains operational | ✅ | L: full backend regression at `49a2b4b`: **3,863 passed, 0 failed, 120 environmental skips** (TEST_REPORT §2). Two Phase 4 regressions found by the suite (a `plugin.version` policy change; a rollback-keep FK) were fixed. Frontend 538/538; OpenAPI change additive; `closure --check` passes; frozen `app/aureon` untouched; budgets unchanged except the new `builder` budget (default $0) | ✅ (subject to the production runbook validation) | n/a |
| 12 | Untrusted execution remains disabled until approved isolation is validated | ✅ | S: no execution path in `app/builder`; the sandbox launcher and untrusted execution stay disabled (Phase 3 settings unchanged); gVisor not installed (not attempted) | ✅ | ❌ by design until B-1/B-2 |

## Summary

| Level | Verdict |
|---|---|
| **Implementation complete** | **Yes.** All 12 criteria are met locally. Criterion 3 rests on a mock provider (the real provider is unverified) and criterion 10 has documented UI gaps (no screen-reader pass; editor gaps). |
| **Deployment-ready** | **Conditionally, as a dark launch** (flags off, AI off, budget $0), after the owner's approval, a full-dump backup, migration 0051 plus a `roles.sql` re-apply, and the runbook validation steps (production approval flow, cross-user 404s). Not ready for real AI. |
| **Generated-plugin activation-ready** | **No.** It needs gVisor installed and validated (B-1, B-2), executable tests of generated packages in the sandbox, a production approval-flow validation (B-8), and the Phase 3 `scan_source` cookie gap closed (H-3). |
