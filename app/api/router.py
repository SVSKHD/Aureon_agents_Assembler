from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    agents,
    ai,
    ai_artifacts,
    app_settings,
    approvals,
    artifact_store,
    audit_events,
    aureon_v163,
    auth,
    builder,
    code,
    devops,
    dhan_auth,
    dhan_feed,
    finance,
    fitness,
    fitness_ai,
    github,
    github_actions,
    github_issues,
    github_pulls,
    github_webhooks,
    health,
    images,
    kratos_ai,
    learning,
    learning_ai,
    learning_courses,
    live,
    market,
    mt5_push,
    mt5_records,
    music,
    music_admin,
    observatory,
    orchestrator,
    paper,
    places,
    plugins,
    profile,
    public,
    repairs,
    reviews,
    runtime,
    stock_signals,
    storage,
    studio,
    studio_content,
    studio_context,
    studio_creative,
    studio_editor,
    studio_insights,
    studio_library,
    studio_motion,
    studio_planner,
    studio_publishing,
    studio_qa,
    studio_retention,
    studio_speech,
    system,
    trading,
    transcribe,
    trips,
    ui_manifest,
    voice,
    workflows,
)

api_router = APIRouter(prefix="/api")
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(finance.router)
api_router.include_router(ai.router)  # /api/ai: Claude chat, approvals, usage (docs/26)
api_router.include_router(ai_artifacts.router)  # /api/ai/artifacts (docs/48)
api_router.include_router(kratos_ai.router)  # /api/v1/kratos/ai/complete (bearer; docs/39)
api_router.include_router(orchestrator.router)  # /api/v1/orchestrator: tokens, JWKS (docs/41)
api_router.include_router(images.router)
api_router.include_router(agents.router)
api_router.include_router(trading.router)
api_router.include_router(market.router)  # /api/trading screener, watchlists (docs/35)
api_router.include_router(stock_signals.router)  # /api/trading/stock-signals (docs/37)
api_router.include_router(live.router)  # /api/trading/live/*, /api/trading/chart (docs/38)
api_router.include_router(mt5_push.router)  # /api/trading/mt5/ingest (bearer) + dashboard reads
api_router.include_router(mt5_records.router)  # records/bars (bearer), dataset (docs/36)
api_router.include_router(paper.router)
api_router.include_router(code.router)
api_router.include_router(public.router)
api_router.include_router(github.router)  # /api/v1/github
api_router.include_router(github_issues.router)  # /api/v1/github issues, links, operations
api_router.include_router(github_pulls.router)  # /api/v1/github pulls + gated operations
api_router.include_router(github_actions.router)  # /api/v1/github …/actions (Phase 17)
api_router.include_router(github_webhooks.router)  # POST /api/v1/github/webhooks (public, HMAC)
api_router.include_router(approvals.router)  # /api/v1/approvals
api_router.include_router(audit_events.router)  # /api/v1/audit/events
api_router.include_router(voice.router)  # /api/v1/voice/intent (navigation only)
api_router.include_router(transcribe.router)  # /api/v1/voice/transcribe (docs/44)
api_router.include_router(repairs.router)  # /api/v1/repairs (Phase 18 self-repair)
api_router.include_router(reviews.router)  # /api/v1/reviews + …/pulls/{n}/claude-review
api_router.include_router(app_settings.router)  # /api/v1/settings (runtime settings + secrets)
api_router.include_router(dhan_auth.router)  # /api/v1/dhan/auth (Dhan API key login)
api_router.include_router(dhan_feed.router)  # /api/v1/dhan/feed (feed health, reconnect)
api_router.include_router(ui_manifest.router)  # /api/v1/ui/manifest + /api/openapi.json (auth)
api_router.include_router(devops.router)  # /api/v1/devops (DevOps dashboard, docs/32)
# /api/v1/storage: the Storage Manager (admin; docs/52-storage.md)
api_router.include_router(storage.router)
api_router.include_router(studio.router)  # /api/v1/studio (docs/54)
api_router.include_router(studio_context.router)  # what projects know, and agents' tasks
api_router.include_router(studio_motion.router)  # graphics made of HTML
api_router.include_router(studio_speech.router)  # when each word is said
api_router.include_router(studio_editor.router)  # edits, uploads, render plans and renders
api_router.include_router(studio_creative.router)  # creative Claude jobs, text suggestions
api_router.include_router(studio_qa.router)  # checks of a finished video
api_router.include_router(studio_library.router)  # reusable media and templates
api_router.include_router(studio_publishing.router)  # accounts, publications, OAuth callback
api_router.include_router(studio_insights.router)  # calendar, insights, weekly reports
api_router.include_router(studio_content.router)  # content outside Studio, project labels
api_router.include_router(studio_planner.router)  # content rules, next free posting time
api_router.include_router(studio_retention.router)  # archive, restore, recheck
api_router.include_router(studio_publishing.media_router)  # /api/public/studio-media/{token}
api_router.include_router(system.router)  # /api/v1/system (Phase 22 integrations card)
# /api/v1/ingest/* + the V1.6.3 reads (role bearer tokens, docs/34)
api_router.include_router(aureon_v163.router)
# /api/v1/music: music library + renders (API keys / Aureon tokens; no session, docs/46)
api_router.include_router(music.router)
# /api/v1/music/admin: music clients and API keys (admin session + CSRF, docs/46)
api_router.include_router(music_admin.router)
# Phase 2 shared capability registry: plugins, workflow versions/runs, durable traces.
api_router.include_router(plugins.router)  # /api/v1/plugins
api_router.include_router(workflows.router)  # /api/v1/workflows
api_router.include_router(observatory.router)  # /api/v1/observatory
# Phase 5 E: large agent artifacts on the HDD (docs/platform/PHASE_5_ARTIFACT_STORE.md).
api_router.include_router(artifact_store.router)  # /api/v1/artifact-store
# Phase 3: graph workflow runs for the Astra runtime workspace (PHASE_3_CONTRACTS.md 8).
api_router.include_router(runtime.router)  # /api/v1/runtime
# /api/v1/fitness: workouts, routines, programs, records, body, sync, export (docs/49)
api_router.include_router(fitness.router)
# /api/v1/fitness/ai: the Fitness Agent (consent + per-workflow switches; docs/49)
api_router.include_router(fitness_ai.router)
# /api/v1/learning: Learning Studio evidence, mastery, Memory Lab (docs/51)
api_router.include_router(learning.router)
# /api/v1/learning/mentor and /ai: the Learning mentor (docs/51)
api_router.include_router(learning_ai.router)
# /api/v1/learning/catalog, /courses, /paths: the course builder (docs/51)
api_router.include_router(learning_courses.router)
# /api/v1/profile: the owner's profile editor; the public read is /api/public/profile (docs/53)
api_router.include_router(profile.router)
# /api/v1/places: Places to Visit, collections, visits, Maps links (docs/50)
api_router.include_router(places.router)
# /api/v1/trips: trips, stops, schedule, route, the Trip Assistant (docs/50)
api_router.include_router(trips.router)
# Phase 4: /api/v1/builder, the Agent Builder (docs/platform/PHASE_4_ARCHITECTURE.md 1.5)
api_router.include_router(builder.router)
