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

## Courses: catalog and course builder (migration 0053)

`app/learning/catalog.py` is a taxonomy only (18 categories, ~110 technologies, four levels, the
official documentation root where known). It holds no lessons: a technology becomes studiable
only through a course the person created and published, so any technology can be learned
without a frontend deployment.

Tables (schema `learning`): `courses` (the approved syllabus `plan`, a `pending_plan` revision,
`review` = duplicates, prerequisites, sources; `last_concept` for resume), `course_lessons`
(one per concept id, `status` planned → generating → generated → validated | failed | removed,
`published`, `content`, `checks` per exercise, `extras`), `course_jobs` (kind, status, `steps`
with each step's AI provider, model and tokens), `paths` (ordered course ids).

Flow (`app/services/learning_courses.py`, routes `app/api/v1/learning_courses.py`):

1. `POST /courses/plan` (202, job): one model call for the syllabus, checked by
   `courses.check_plan` (shape, concept ids `technology.module.concept`, uniqueness), asked again
   once on failure; then duplicate and prerequisite detection against the person's courses and
   the docs links (listed, not fetched). The job ends `needs_approval` with a draft course.
2. `PATCH /courses/{id}/plan`: deterministic edits (reorder, rename, remove, add a lesson or a
   practice module, title, level), re-checked like a generated plan.
3. `POST /courses/{id}/approve`: lesson rows are created and the first module is generated,
   ONE model call per lesson (at most 10 per job; `POST /generate` for the next module).
   `courses.check_lesson` rejects lessons whose shape or trace is wrong and marks each exercise
   `passed` (structure-only kinds), `needs_run` (JavaScript), `not_runnable` (other languages,
   shown as worked examples and never graded), or `failed`.
4. `POST /courses/{id}/lessons/{lid}/checks`: the app runs the JavaScript in its sandboxed frame
   (opaque origin, no network) and reports results. Predict-the-output answers are replaced by
   the real output; a fix-the-bug exercise passes only if its tests fail on the bug and pass on
   the fix. A lesson with at least two passing exercises is `validated`. Learner code never runs
   in this process. Limitation: the results come from the person's own browser and only decide
   what that person's own course offers.
5. `POST /courses/{id}/publish`: validated lessons become studiable; availability is `full`,
   `partial` or `none`.
6. `POST /revise` → `needs_approval` with a diff (added, dropped, kept); `POST /revision`
   accepts or rejects. Concept ids that stay keep their lesson rows and all evidence; dropped
   ones are `removed` (evidence kept). `POST /lessons/{lid}/more` appends extra explanations or
   examples (marked unchecked).

Every model call goes through the gateway with agent `learning:course`, budget `learning`, the
same gates as the mentor, and an `ai_invocations` row (purposes `course_plan`, `course_revise`,
`course_lesson`, `course_more`). A job left `running` for 10 minutes (a restart) reads as failed.
Export and delete-all include courses, jobs and paths.

## Reliable lesson generation and the job queue (migration 0054)

Lessons used to be one model call whose long answer hit the output limit and was cut off mid-JSON
("Expecting ',' delimiter" at exactly the token limit). Now:

- **Two smaller calls per lesson**: the core (explanation, syntax, example, visual, mistakes,
  memory, docs, flashcards; ≤ 4000 output tokens) and then the exercises, written against that
  core (≤ 4000). Each part is checked and **saved as soon as it passes**; a lesson whose exercises
  failed keeps its core (`content._partial`), so a retry writes only the exercises.
- **Truncation is detected** (`stop_reason == "max_tokens"`, recorded as invocation outcome
  `invalid_output`, error `max_tokens`) and the **bounded repair** asks once more for a shorter
  answer with the reason. The plan job keeps its own single retry.
- **One writing job per course** (`409 job_running` with the running job's id). Jobs beat every
  30 s; a job silent for 3 minutes (its process died: a restart, a crash) reads as `failed`
  ("interrupted"), and its lessons that were being written become `failed` with that reason, so
  Retry resumes them. `POST /courses/jobs/{id}/cancel` stops after the part being written
  (`cancelled`; lessons not reached go back to `planned`).
- Step accounting adds up every call of a step (retries included): calls, tokens, cost, time.
- Published lessons stay studiable while other lessons are written.

## Course packs (app/learning/packs/, migration 0054)

Prebuilt, versioned courses that can be studied at once without AI. See the module docstring of
`app/learning/packs.py` for the format and rules. `scripts/validate_learning_packs.py` checks a
pack's structure and **executes** its exercises (JavaScript / TypeScript with Node, types
stripped; Python; Go; SQL on SQLite); `tests/test_learning_packs.py` runs it in CI (Node 22 and
Go are set up there). `GET /packs` lists them with what can be graded in the browser;
`POST /packs/{id}/enroll` copies one into the person's courses (published, checks recorded,
`source = 'pack'`, one per person); `POST /courses/{id}/pack-update` moves to a newer version,
matching lessons by concept id so progress stays. Prebuilt courses cannot be edited or revised.

Shipped (beginner level, 8 lessons each, 525 exercises in total): javascript, typescript, python,
go, react, vue, nodejs, sql, docker, jenkins, system-design, ai-engineering.
