# Studio creative continuation: B9–B18

Base: #118 (studio/p8-contract at 2dc952aa2da6a417e0ae40afbd1651959b592969).
#119 is **B9a only**: an editable delivery gate, not completion of B9 or of the studio.
No migration, provider calls, new paid plan, production deployment, frontend repository change
or Aquakart changes. Keep the existing preview/feature flags and zero-budget defaults.

## B9a: editable-v1 creative delivery

New creative project requests record `delivery_profile=editable-v1` in the existing run request.
The Claude runner gets a brand/project-specific example and the schema as local files, not a
large inline prompt. This preserves the old contract for already queued runs and manual imports.
It must deliver the original video, cover, nonempty caption, schema-4 timeline and separately
registered sources. Legacy flattened-only uploads may still be imported manually.

The new validator uses the v4 JSON Schema exported from the actual Studio frontend Phase 1.12
`src/lib/schema.ts` using Zod 4.6.7
(`z.toJSONSchema(projectSchema, { target: 'draft-2020-12', io: 'output' })`).
The frontend PR should eventually own schema export and an automated digest/drift check.
Existing structural v4 import validation remains unchanged for manual/older projects.

A creative delivery must have a scene-local visible editable visual layer in every scene.
Clips and transitions cannot run past their scenes. All references must be registered.
The finished MP4 cannot double as a source layer, even if copied under another asset ID.
Source media must be readable and compatible with the track, and timed clips must fit the
source unless extended. Probe rounding permits one source frame of tolerance.
The finished video dimensions, constant frame rate and frame count must match the timeline.
No invalid generated project is registered; the paid output folder remains for repair, and
the run's existing cost settlement is retained. No automatic second AI run.

This is a **structural/media** gate, not proof the timeline visually matches the MP4.
It does not guarantee text or sound weren't already baked into a scene asset, render effects,
check frontend cross-reference semantics beyond the named checks, validate all effect parameters,
or supply an editor compositor. Real creative outputs and renderer parity remain gates.

### Evidence

- `python -m unittest discover -s tests -p test_studio_creative_delivery.py -v`: 13
  offline tests passed, including malformed/flattened delivery, missing coverage, bad media,
  mismatched frame grids, and disguised final MP4 sources.
- The Phase 1.12 frontend schema export ran through a temporary Vitest test. A second temporary
  Vitest test passed against the generated example using the real `parseProject`, `checkProject`
  and `splitClip`, checking the other scene did not change. No permanent frontend edits.
- `python -m compileall -q app tests` passed for the available source subset.
- `tests/test_studio_creative_db.py` has an upgraded stub and a new regression proving
  rejection/preservation/cost settlement without duplicate jobs. PostgreSQL and the full
  repository are not available locally: run them in CI and in Claude's isolated review environment.
  Local Ruff and full mypy were not available. No real Claude, GPT, AI Awaaz or social calls.

## Status

B9a to B18 are built, each in its own draft pull request (#119 to #130). What passed, what was only
simulated and what is blocked: docs/56-studio-readiness.md. The table below is the original plan.

## Stage gates for Claude Code

Use the full repository, ordered PR stack, and the separate ASTRA/Studio frontend source.
Audit code first and reuse the implemented features from #111–#118; do not rewrite them.
Use a new draft PR per independently testable phase. Do not merge or deploy; merging main
auto-deploys. Maintain the same API version unless a reviewed contract change is required.

| Stage | Deliverable | Evidence required before accepting |
|---|---|---|
| B9a | This editable delivery gate | CI green, schema drift review, manual import unaffected, database tests, valid sample editable in actual frontend |
| B9b | Real Claude runner/container and existing login; progress, cancellation, job accounting | Build isolated image; bounded small real job only with approved budget; cost, retry, output and recovery checks |
| B9c | GPT image and AI Awaaz providers via authorized existing integrations | Verify actual provider contracts; opt-in keys and budgets; mocks first; segment-level regeneration, brand voice, stored assets and known/unknown cost; no credentials in logs |
| B10 | Native compositor with actual Phase 1.12 semantics | Studio timeline to preview and export; fixture-based parity for media, text, transforms, cuts, transitions, keyframes, audio, masks and effects; explicit unsupported effects; no silent approximation |
| B11 | Structured AI edit proposals and targeted rerendering | Revision-bound patch, validation, user approval; reuse unaffected source/scene cache, no AI for deterministic edits; compare unchanged frame hashes and changed regions |
| B12 | Shared/private creative library | Asset fingerprints, licenses, brand permissions, reusable effects and visual/narration/Blender sources; regression tests |
| B13 | Video QA | Actual ffprobe, frame, audio, caption, safe-area and logo checks; explicit AI assessment limits; approval required for publish |
| B14 | Real OAuth and scheduling | Authorized test accounts only; exact-content approval, idempotency, retry/reconciliation, platform-specific failure cases; no test publishes without permission |
| B15 | Insights and weekly reports | Real read-only metrics, missing vs zero, platform differences, per-brand reports; no invented retention or reach |
| B16 | Content and calendar | Independent schedules and read-only aggregation into Spasta Calendar or an explicit gap; no duplicate scheduler |
| B17 | Backup and retention | Independent media backup target, checksum/restore drill, disk quota; retention disabled until a real restore succeeds |
| B18 | MCP + end-to-end | Brand-scoped tools using same permissions/budgets/approvals; full workflow on test brand, no impact to AquaCRM or other services |

### Non-negotiables

- Studio owns MotionDozze, SVSKHD, and Seven Hills Tirupathi. Aquakart stays in AquaCRM.
- Existing hardware only. Media and cache on HDD, deployment on existing SSD when appropriate;
  leave database placement unchanged until separately decided. Use existing scheduler limits.
- No secrets in GitHub, chat, assets, manifests, worker output or job progress. Separate authorized
  provider credentials; show actual spending when known. No provider call without budget.
- Imported media/source must not run as code automatically. Preserve source and approvals.
- Manual frame/scene edits use deterministic execution; AI is opt-in and scoped to the needed
  revision and scene. No regeneration of the entire reel for ordinary edits.
- The creative handoff is not approved merely because of green CI. Maintain a per-stage report:
  exact commit, status (PASS/FAIL/BLOCKED/NOT RUN), tests and commands, real vs fake providers,
  failing test and code location, changes needed, resource usage, measured output and next gate.
  Re-run relevant prior-stage tests after changes. Do not claim an unrun test passed.
