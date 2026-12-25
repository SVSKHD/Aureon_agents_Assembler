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
- The mentor: `app/api/v1/learning_ai.py` (`POST /api/v1/learning/mentor`, SSE; `GET /ai/status`,
  `GET /ai/invocations`), prompt `app/learning/mentor.py` (pure). Through the Claude gateway as
  agent `learning:mentor`, budget `learning`. Gates before any call: exam mode (409), server switch,
  the person's AI switch (403), admin pause of agent `learning` or `claude`, configured, model, rate
  limit. Closing the stream cancels the call. Each call is an `ai_invocations` row (no content).
- Settings (`app/learning/settings.py`, kept out of core config because of the plugin closure):
  `LEARNING_AI_ENABLED` (false), `LEARNING_AI_BUDGET_USD` (0 = refused), `LEARNING_AI_MODEL` (empty =
  the fast model), `LEARNING_AI_REQUESTS_PER_MINUTE` (12), `LEARNING_MENTOR_MAX_TOKENS` (900).
- Tests: also `tests/test_learning_ai_db.py` (scripted fake Claude, no network).
- Not yet: server-side code execution through the sandbox launcher (never in the API process).
