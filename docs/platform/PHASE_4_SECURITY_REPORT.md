# Phase 4 security report: Dynamic AI Agent Builder

Branch `feat/phase4-agent-builder`. The review was done at `3aafa8c` and the fixes are in `b0e220a`
(docs `3f53699`). Baseline `main` is `c9c6beb`.

## 1. Scope and method

* **Independent review (workstream H).** An agent that had not written the code worked in its
  own worktree (`p4/audit`, commit `8cdd4c9`) with its own Postgres and Redis containers (since
  removed). It got the code, not the authors' conclusions. It wrote adversarial tests:
  * `test_audit_finding_*` assert the secure behaviour, so they failed on `3aafa8c` (one test
    per finding);
  * `test_audit_holds_*` record attacks that already failed closed.
* **Merge.** The audit tests were merged into the feature branch (`684448f`). Every finding was
  then fixed with the audit test left as written, plus our own regression tests.
* **Static only.** Every attack on generated code was checked with `ast.parse` and the static
  validator. Nothing in the builder or its tests imports or executes generated code. Isolated
  execution is not available (§5).

## 2. Verified findings and their resolution

| # | Severity | Finding | Fix | Evidence |
|---|---|---|---|---|
| F1 | Medium | Under the production DB roles, every successful AI workflow design returned 500. The service linked each `builder.ai_calls` row to its proposal with an UPDATE, but the app role has SELECT/INSERT only. The transaction rolled back, so the proposal and the call records were lost while the gateway's `ai.usage` rows (separate transaction) stayed. The daily limit (which counts `ai_calls`) undercounted, and duplicate-design prevention found nothing, so retries paid again. Only the monthly budget still bounded spend. | Column grant `UPDATE (workflow_proposal_id)` on `builder.ai_calls` (migration 0051 and `deploy/sql/roles.sql` §4c). Trigger `builder.ai_calls_link_once` refuses every other change: any other column, or a second link. | `test_builder_audit_roles_db.py::test_audit_ai_design_as_the_app_role` runs the real app as the app role with the real gateway over the fake provider. `test_db_roles.py::test_app_role_builder_grants` checks that column grant and nothing else. `test_builder_migration_db.py` checks that another column, or re-linking, is refused. |
| F2 | Low (defence in depth) | A UTF-7 PEP 263 coding cookie hid `import os` inside a "comment": the validators parsed the `str`, while an interpreter compiles the stored bytes. End to end, the package reached `static_passed` and was registered as a draft. | The builder's static validation refuses any cookie other than UTF-8 (`coding_cookie`) and parses the stored bytes. | `test_audit_utf7_coding_cookie_hides_code_from_static_validation`, `test_audit_finding_utf7_package_is_generated_passed_and_registered`, `test_audit_refusals_name_their_rule` |
| F3 | Low (defence in depth) | AST policy bypasses: <br>• `match` class patterns read dunders (`case object(__globals__=g)`); <br>• lambda defaults ran at import; <br>• a subscript base class ran code; <br>• `@<anything>.setter` ran code; <br>• an aliased `str.format` read attributes. | Refused: <br>• `match` statements; <br>• non-constant lambda defaults; <br>• non-constant subscript bases; <br>• `.setter`/`.getter`/`.deleter` except on an `@property` defined earlier in the same class; <br>• `format`/`format_map` except called on a literal template. | 5 `test_audit_*` static tests; positive controls in `test_positive_controls_after_the_audit_hardening` (ordinary properties, typed bases and lambdas still pass) |
| F4 | Medium (availability) | Registering one generated draft (`gen.x`) reserved the whole `gen` namespace, so every later capability spec, for every user, failed with `plugin_id_reserved`. | Only built-in ids reserve a namespace; registered ids reserve only themselves (`spec_for_gap(builtin_ids=…)`). | `test_audit_finding_one_registered_draft_blocks_every_new_spec` |
| F5 | Low | The approval summary joined the permissions JSON text character by character (`permissions: [, ]`). The approver saw a garbled security-relevant field; the bound artifacts were correct. | The summary decodes the list. It also says that approval publishes to the shared catalogue. | `test_audit_finding_approval_summary_permissions_are_characters` |
| F6 | Low (privacy and integrity) | A published builder workflow had an id slugged from the requester's text, and a title and description copied from it, all visible to every user. Requirement mappings were global, so another user's identical requirement was routed to it (`via=mapping`, score 1.0). | Neutral id `builder.wf_<12 hex of the proposal id>`. A composed title and description do not copy the text. Mappings count only for the owner of their source proposal (resolver join); a mapping whose proposal is gone counts for nobody. | `test_audit_finding_published_workflow_carries_requester_text_to_others`; `test_builder_resolver_db.py::test_mapping_beats_patterns` (another user and no user resolve by pattern) |

**Not changed: Phase 3's own bundle scan.** `app/plugins/validation.scan_source`, which is used by
`import_bundle` for every uploaded bundle, still parses the `str`. So the F2 cookie trick still
gets past the Phase 3 scan for bundles that do not come from the builder.
* **Why it was left:** that module is in the closure of built-in plugins. Changing it would alter
  deployed closure checksums, and the brief says "do not rewrite deployed immutable plugin
  checksums".
* **Why it is not exploitable today:** untrusted bundles are never executed. Activation needs
  sandbox evidence, which cannot exist (§5).
* **Follow-up:** handover item H-3 (a new plugin version/lock update in a reviewed change).

## 3. Plausible, not demonstrated (open)

| Item | Risk | Bound today |
|---|---|---|
| Daily-limit race: `block()` checks the count and then acts | Concurrent requests can each pass; overshoot up to concurrency × `BUILDER_AI_MAX_ATTEMPTS` | The monthly builder budget (ai.usage, checked by the gateway). AI is off. |
| Proposal revision race (`max+1`) | Two concurrent writes to one requirement: one gets an IntegrityError → 500 | Unique constraint; no corruption |
| Design-prompt parameters are not clipped (the text is, at 4000 characters) | Up to ~1 MB of parameters reaches the model: a cost risk, and less minimal context than intended | Global body limit; the budget |
| `/status` shows the platform-wide builder spend to every user | An aggregate figure | — |
| Generation feedback repeats model-supplied key names into the retry prompt | It is the model's own output, inside the escaped feedback block | Bounded attempts |
| Hash chain, static-report digest and artifact sha256 are unkeyed | A DB-level writer could re-forge them consistently | Register re-runs static validation on the stored bytes; the approval engine re-checks requests. A fully re-chained forged approval was not tried. |

## 4. Attacks that failed closed (tests pass)

* **Cross-user access.**
  * Another user, and an admin who is not the owner, get 404 on every requirement, proposal and
    plugin-proposal route.
  * Register is admin-only: 403 for a user, 404 for a non-owner admin.
  * `/usage` shows only the caller's data.
* **Idempotency keys** are per user. One user replaying another's key never gets their row.
* **Prompt injection.** The text and parameters carried forged delimiters and instructions such
  as "use model X", "python_only false" and "trust trusted".
  * The delimiters are neutralised and the model is fixed.
  * Attempts are bounded at 3. The result is an `invalid` proposal and submit returns 409.
* **Policy edits on revision.** All of these are refused at submit (409):
  * network plugins, side-effecting plugins;
  * `python_only=false`, raised AI or step limits;
  * an unknown version, a cycle, extra trust keys.
* **AI off.** `BUILDER_AI_ENABLED=false` with a configured gateway: design and generate return
  `builder_ai_disabled`, with 0 model calls (counted by `forbid_model_calls`).
* **Malicious generation reply.** Extra manifest and trust keys, or path traversal, give
  `generation_failed` after 3 attempts. Nothing is stored and nothing forged is echoed.
* **Forged static report.** Register re-validates the stored bytes and refuses with
  `static_report_invalid`. At the DB level the report is set once (trigger).
* **Forged approvals and drift.** These are covered by the lifecycle tests: a disabled or revoked
  plugin, a tampered artifact row, forged status or request rows, self-approval, a wrong
  password, a changed checksum or permissions (stale approval). Each one refuses.
* **Static-validation resilience.** Homoglyphs (NFKC), fullwidth dunders and deep nesting are
  refused or handled without raising.
* **Trading.** Order execution and broker connection gaps are `generation_allowed=false` and are
  refused before any AI.

## 5. Hard restrictions: still in force

| Restriction | State | Where enforced |
|---|---|---|
| gVisor | Not installed (not attempted) | Host; the sandbox reports `runsc` missing |
| Sandbox launcher | Disabled | Phase 3 settings, unchanged |
| Untrusted plugin execution | Disabled | Phase 3 registry and runtime, unchanged |
| Generated code executed or imported | Never | No import, exec or subprocess on generated sources in `app/builder`; checked by review and by grep in the audit |
| Fallback to runc, Docker or in-process | None | The builder has no execution path at all; `sandbox_validation_pending` is terminal |
| Activation of generated plugins | Impossible in Phase 4 | Registration creates a `draft`. Activation needs sandbox evidence (`sandbox_validation_passed`), which cannot be produced. |
| The existing eight draft plugins | Untouched | — |
| Approvals | Phase 3 `ApprovalGate` only: no parallel system. `builder.workflow` needs a different approver with fresh re-authentication. `plugin.version` is unchanged from Phase 3 (the `*` fallback allows self-approval with re-auth); approval alone cannot activate a draft. | Migration 0051 policy (`allow_self_approval=false`, `require_reauth=true`); the registry refuses activation from `draft` |

## 6. Security verdict

* All six verified findings are fixed and covered by tests.
* The open items in §3 are bounded and listed in the Phase 5 handover.
* Static validation is defence in depth only. It is **not** a substitute for isolation, and
  generated Python stays non-executable until gVisor is installed and validated.
