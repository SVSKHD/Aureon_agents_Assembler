# 51 — Learning Studio

Backend of the Astra Learning tab. App contract: ASTRA-FRONTEND `app/docs/learning-api.md`;
status and plan: `app/docs/learning/TRACKING.md`.

- Routes: `app/api/v1/learning.py` (`/api/v1/learning`), service `app/services/learning.py`,
  schemas `app/schemas/learning.py`, tables `app/models/learning.py` (schema `learning`,
  migration 0051: evidence, cards, preferences, ai_invocations; `ai.usage` budget `learning`).
- Pure, deterministic logic (no LLM): `app/learning/mastery.py` (credit, skills, levels,
  retention, dashboard indicators) and `app/learning/srs.py` (spaced repetition).
- Evidence is append-only and the only source of scores; nothing stores a score. The activity
  decides the skill; hints, revealed solutions, guided (mentor) mode and self-grading lower credit.
- Mastered needs understanding, recall and applying ≥ 0.8, passes on two different applied
  items, and retention ≥ 0.7 (recall ≥ 3 days after the first pass).
- Every row is the user's own (404 across accounts); writes are idempotent by `client_id`;
  export and delete-all are audited with counts only. Downgrade of 0051 refuses while rows exist.
- Tests: `tests/test_learning_unit.py`, `tests/test_learning_db.py` (`make test-db`).
- Not yet: the mentor (AI gateway, budget `learning`, `ai_invocations` rows), server-side code
  execution through the sandbox launcher (never in the API process).
