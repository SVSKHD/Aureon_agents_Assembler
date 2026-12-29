# Phase 5, Workstream C: atomic daily builder AI limit

## The defect

`BuilderAi.block()` compared the user's sent calls today (`builder.ai_calls` rows with a
`usage_id`) with `BUILDER_AI_CALLS_PER_DAY`. Those rows are written **after** the model call,
in the caller's transaction. So:

1. Requests that arrive together all see the same count and all pass. Reproduced on a test
   database: 9 concurrent requests against a limit of 3 sent 9 calls.
2. A builder operation that rolls back also removes its `ai_calls` row, so a call that was
   really sent (and paid for) stopped counting.

The monthly budget was not affected. `ai.usage` reservations were already serialized with
`pg_advisory_xact_lock(hashtext('ai_budget'))`.

## The fix (migration 0056)

`builder.ai_reservations` holds one row per call a user may send:

- **Taken before the call.** `BuilderAi.reserve()` takes
  `pg_advisory_xact_lock(hashtext('builder_ai_daily'), hashtext(user_id))`, counts the user's
  reservations for the Asia/Kolkata day, and inserts a `reserved` row.
- **Committed immediately.** All of that happens in the reservation's **own** transaction
  (from the gateway store's session maker), which commits before the model is called. Every
  process sees the reservation immediately, and it survives a builder rollback.
- **Settled once:**
  - `sent`: the request went down the provider path. This covers ok, invalid output, error,
    and a model refusal.
  - `released`: only a pre-send gateway refusal with no `ai.usage` row (`budget_exceeded`,
    `model_not_priced`, `ai_not_configured`).
  - A database trigger refuses any other change.
- **Fail closed.** `reserved` and `sent` both count. A crash or cancellation between reserve
  and settle leaves `reserved`, which keeps counting. A failed settlement is logged and also
  keeps counting.
- **Transition.** `ai_calls` rows with a `usage_id` that no reservation links (written before
  0056) are added to the count. Production has none: builder AI has never been enabled.
- `block()` remains only an early, cheap answer. The binding decision is `reserve()`.

Grants:

- The app role gets SELECT and INSERT, plus `UPDATE (state, usage_id, call_id, settled_at)`.
  It has no DELETE or TRUNCATE.
- Read-only roles get SELECT.
- `call_id` has no foreign key, because the `ai_calls` row may roll back.

## Rollback

- `ROLLBACK_SAFETY = "keep_data"`.
- The downgrade drops the table only while it is empty. Otherwise it refuses, and `deploy.sh`
  then stops with "ROLLBACK BLOCKED" (exit 4) and notifies the owner.
- Tested by `tests/test_builder_ai_reservations_db.py::test_downgrade_keeps_data`.

## Tests (test database only, scripted fake model, no real AI calls)

`tests/test_builder_ai_reservations_db.py` checks:

- 9 concurrent requests on separate connections with a limit of 3: exactly 3 sent.
- 8 separate OS processes: exactly 3 reservations won.
- A rolled-back operation still uses its call.
- Unsettled reservations keep counting, and yesterday's do not count.
- A pre-send refusal releases its reservation.
- A failure after the send keeps the reservation.
- Settled reservations are immutable.
- The downgrade refuses while the table has data and is reversible when it is empty.

`tests/test_builder_ai_unit.py` checks that the lock is taken and the reservation is settled.

The Phase 4 flags are unchanged and still off in production (`BUILDER_AI_ENABLED=false`,
`BUILDER_AI_BUDGET_USD=0`).
