# Spasta Studio B8 — staged backend integration (draft)

This proposal brings the separately tested B8 source into Aureon's repository and
adds a narrow, same-origin development preview using the existing AdminRequired
dependency (session + role + CSRF). It is not a production deployment. The current
Aureon app factory, provider gateways, PostgreSQL, scheduler, and review service are
not replaced. Aquakart stays outside Studio; the reference allows only the three
requested Studio brands.

## Files and boundaries

* `app/studio/b8/studio_backend/`: imported reference B8 domain/services, workers,
  OAuth/Reel adapter, generation contracts, analytics, retention. Workers are **not**
  registered with Aureon's scheduler and nothing starts them.
* `app/studio/b8/contracts/`: schema contracts shipped as package data. The old
  generated OpenAPI snapshot is not presented as the native API. Aureon's existing
  OpenAPI generator remains the canonical host API.
* `app/studio/preview.py`: explicit method/path allowlist, disabled by default and
  impossible to mount in ENV=prod. Uses Aureon admin + HMAC-CSRF auth, not the
  standalone reference bearer. All external capabilities are explicitly disabled
  independent of B8 environment variables. Generic UI metadata is hidden.
* `app/api/v1/studio.py`: authenticated, read-only integration status in all environments.
* `tests/studio_b8/`: imported synthetic/fixture regression tests; no real user video
  is committed. `tests/test_studio_preview.py`, `tests/test_studio_host.py` exercise
  the route boundary and host wiring. Existing CI picks up the tests.
* The imported B8 code and fixtures retain their original formatting temporarily;
  their narrow Ruff/mypy exclusions are not applied to any existing code, new host
  wrapper, or host tests. Porting and removing these exclusions is a review item.

## Private local preview only

Install the optional `studio-preview` extra in a dev/test checkout. Create a dedicated
directory with mode 0700 owned by the API process, point `STUDIO_PREVIEW_ROOT` at it and
set `STUDIO_DEV_PREVIEW_ENABLED=true` with ENV=dev/test (`app/studio/settings.py`). There is
no default root, and a disk that carries the production marker (`DATA_ROOT_MARKER`) is
refused. Do not use live storage or the CRM's media. Example:

```sh
pip install -e '.[dev,studio-preview]'
export STUDIO_PREVIEW_ROOT="$HOME/studio-preview"  # absolute, isolated, not the data disk
mkdir -m 700 "$STUDIO_PREVIEW_ROOT" "$STUDIO_PREVIEW_ROOT/media" "$STUDIO_PREVIEW_ROOT/db"
```

Use Aureon's own authenticated test session and CSRF token for writes. The reference
creates a private SQLite DB in the preview directory only. Read status at
`/api/v1/studio/integration-status`. Preview `/api/v1/studio/brands`, import a completed
test folder, read and revise a project, preview the registered assets, approve an exact
revision and read account/queue/calendar state. This is domain-contract validation only:
no render workers, no CLI, no external OAuth, no direct publishing, no cleanup. Even
when the flag is set with ENV=prod, the preview does not mount.

## Hard production blockers (do not merge as production-ready)

1. Port SQLite transactions/DDL and queue claims to the existing PostgreSQL/Alembic
   model; test migration/rollback, row locks, unique constraints, and failure recovery.
2. Explicit brand-level grants for actual principals, audit trail, approval-gate mapping.
   Preserve the existing secure session and CSRF behavior; frontend must send CSRF
   headers. Bind OAuth state and pending-account confirmation to principal/session,
   use encrypted runtime settings, verify official callbacks, redact callback and
   media-grant paths in access logs. Never expose a reference bearer or public grant
   route until separately reviewed.
3. Register bounded Studio task types with the existing scheduler; use the existing
   Claude/gateway/provider budget and trace accounting through typed adapters. Do not
   run a second production API, CLI runner, or duplicate scheduler. External model
   calls require consent and usage records; deterministic edits remain local.
4. Implement live Instagram smoke tests on an authorized test professional account;
   YouTube/Threads OAuth, direct insights mapping, calendar outbox consumer and full
   native editor sync remain open. Ensure scheduling/reconciliation survives retries
   without duplicate posts. No live publishing as part of review.
5. Check trusted media paths and immutable file handles (TOCTOU, hardlinks, races, cleanup),
   measured HDD mount and pressure, OpenSEO/CRM isolation, disk quotas and retention
   after verified destination success. Keep source assets until approval and confirmed
   publishing; require safe retention operator policy.
6. Review reference source conventions and typed API compatibility, narrow or remove
   reference exclusions, and run complete native unit/DB/CI regression and staging
   acceptance. Only then propose production configuration/deployment separately.

## Review checklist for Claude Code

Review the entire draft diff, including imported code and tests, not just the host
wrapper. Use the repo's existing read-only PR review workflow where applicable; it
may reject large or sensitive-shaped diffs by design. If unavailable, use a local
checkout scoped to the PR and inspect each changed file. Do not relax the classifier,
touch server credentials, merge, deploy, post content, or run external providers.
Return severity-ranked findings (file, line, evidence, proposed correction), missing
integration tests and a go/no-go assessment. This is not an approval to merge.

Use `python -m unittest discover -s tests/studio_b8 -v` and
`python -m unittest discover -s tests -p test_studio_preview.py -v` for the
reference/isolated boundary; the native host tests require Aureon's standard test
dependencies. Existing CI covers the rest of the repository, including DB checks.
