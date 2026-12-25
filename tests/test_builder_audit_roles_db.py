"""Workstream H (adversarial audit): the builder under the production database roles.

deploy/sql/roles.sql and migration 0052 give the app role SELECT, INSERT only on
builder.ai_calls (no UPDATE). `service._design` links the design's ai_calls rows to the
proposal they produced with an UPDATE (`call.workflow_proposal_id = row.id`). This test runs
the real app as the app role (tests/test_db_roles.py cluster) with the real BuilderAi and
ClaudeGateway over a scripted FakeClaude (no network) and asserts the secure, working outcome.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway
from app.auth.bootstrap import bootstrap_admin
from app.builder import composer
from app.builder.ai import BuilderAi
from app.builder.contracts import Resolution
from app.builder.settings import BuilderSettings, set_builder_settings
from app.core.config import Settings
from app.main import create_app
from app.models.ai import Usage
from app.models.builder import BuilderAiCall
from app.plugins import catalogue, demos, registry, workflows
from tests.fake_claude import FakeClaude, text_reply
from tests.graph_kit import tuned
from tests.test_builder_composer_unit import DEMO_B_PARAMS
from tests.test_builder_resolver_db import DEMO_B
from tests.test_db_roles import PASSWORD, Cluster, _psql, cluster  # noqa: F401 (fixture)

pytestmark = pytest.mark.db
B = "/api/v1/builder"
KEY = "sk-ant-api03-" + "e" * 40


@pytest.mark.db
async def test_audit_ai_design_as_the_app_role(cluster: Cluster, settings: Settings) -> None:  # noqa: F811
    s = Settings.model_validate({**settings.model_dump(), "DATABASE_URL": cluster.url("app")})
    engine = create_async_engine(cluster.url("app"))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    await bootstrap_admin(maker, "audit-admin@spasta.online", PASSWORD)
    catalogue.install(None)
    ts = tuned(s)
    async with maker() as db:
        await registry.sync_catalogue(db, catalogue.current().specs(), actor="test")
        await db.commit()
    async with maker() as db:
        for wid in demos.DEFINITIONS_V2:
            await workflows.create_version(db, demos.definition_v2(wid), actor="t", settings=ts)
        await db.commit()
    bs = BuilderSettings(_env_file=None, BUILDER_ENABLED=True, BUILDER_AI_ENABLED=True,  # type: ignore[call-arg]
                         BUILDER_AI_BUDGET_USD=Decimal("5"))  # fmt: skip
    set_builder_settings(bs)
    app = create_app(s)
    try:
        async with (
            LifespanManager(app) as mgr,
            AsyncClient(
                transport=ASGITransport(app=mgr.app, raise_app_exceptions=False),
                base_url="https://test",
            ) as c,
        ):
            login = {"email": "audit-admin@spasta.online", "password": PASSWORD}
            r = await c.post("/api/auth/login", json=login)
            assert r.status_code == 200, r.text
            h = {"x-csrf-token": r.json()["csrf_token"]}

            def hk(k: str) -> dict[str, str]:
                return {**h, "Idempotency-Key": k}

            seed = await c.post(f"{B}/requirements", headers=hk("audit-seed-1"),
                                json={"text": DEMO_B, "params": DEMO_B_PARAMS})  # fmt: skip
            assert seed.status_code == 201, seed.text
            async with maker() as db:
                facts = await composer.load_plugin_facts(db)
            defn = composer.compose(Resolution.model_validate(seed.json()["resolution"]),
                                    params=DEMO_B_PARAMS, plugins=facts)  # fmt: skip
            assert defn is not None
            reply = text_reply(json.dumps({"definition": defn, "notes": "ok"}),
                               input_tokens=900, output_tokens=400)  # fmt: skip
            core = s.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
            fake = FakeClaude([reply, reply, reply])
            gw = ClaudeGateway(core, PgUsageStore(maker), client=fake)
            app.state.builder_ai = BuilderAi(gw, settings=bs, core_settings=core)

            text = "plan a trip route and compute the rsi of the candles"
            req = await c.post(f"{B}/requirements", headers=hk("audit-req-1"),
                               json={"text": text, "params": {}, "ai_mode": "allowed"})  # fmt: skip
            assert req.status_code == 201, req.text
            assert req.json()["resolution"]["ai"]["needed"] is True
            rid = req.json()["id"]
            results = []
            for i in range(2):  # the user retries with a fresh key, as a client would on 5xx
                r = await c.post(f"{B}/requirements/{rid}/proposals",
                                 headers=hk(f"audit-design-{i}"), json={"mode": "ai"})  # fmt: skip
                results.append(r.status_code)
            async with maker() as db:
                n_calls = await db.scalar(select(func.count()).select_from(BuilderAiCall))
                n_usage = await db.scalar(select(func.count()).select_from(Usage))
            evidence = {"statuses": results, "model_calls": len(fake.calls),
                        "builder.ai_calls rows": n_calls, "ai.usage rows": n_usage}  # fmt: skip
            # Secure and working: the first design succeeds, the retry reuses it (0 tokens),
            # and every model call has its builder.ai_calls row (daily-limit accounting).
            assert results[0] == 201, evidence
            assert len(fake.calls) == 1, evidence
            assert n_calls == n_usage, evidence
    finally:
        set_builder_settings(None)
        catalogue.install(None)
        await engine.dispose()
    # the grant that causes it
    assert _psql(cluster.admin, "SELECT has_table_privilege("
                 f"'{cluster.roles['app']}', 'builder.ai_calls', 'UPDATE')") == "f"  # fmt: skip
