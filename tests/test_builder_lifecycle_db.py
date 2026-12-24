"""Phase 4 Workstream E against the DB: the `builder.workflow` approval kind on the existing
ApprovalGate (submit -> admin approval with re-auth -> immutable workflow version + mapping),
deny/expiry, drift invalidation, forged approval rows, supersede, proposal immutability, and
the generated-plugin path (admin-only draft registration, stage mapping, no sandbox -> no
validation -> no approval -> no activation). Uses the REAL built-in catalogue."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.security import hash_password
from app.builder import lifecycle
from app.builder.contracts import PluginStage, StaticReport
from app.builder.settings import BuilderSettings
from app.core.config import Settings
from app.integrations import discord
from app.models.approvals import ApprovalArtifact, ApprovalEvent, ApprovalRequest
from app.models.auth import ROLE_ADMIN, Role, User
from app.models.builder import (
    BuilderPluginProposal,
    BuilderRequirement,
    BuilderRequirementMapping,
    BuilderWorkflowProposal,
)
from app.models.orch import OrchWorkflowVersion
from app.plugins import catalogue, demos, registry, validation
from app.plugins.contract import Lifecycle
from app.plugins.redact import digest
from app.runtime.policy import Isolation
from app.services.approvals import (
    ApprovalError,
    ApprovalGate,
    ExecContext,
    artifact_sha256,
    combined_sha256,
)
from app.services.audit import ClientInfo
from app.workflows.definition import WorkflowDefinitionV2
from app.workflows.definition import canonical_definition as canonical_v2
from tests.graph_kit import tuned

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple"
CLIENT = ClientInfo(ip="10.0.0.7")
BUILDER = BuilderSettings(BUILDER_WORKFLOW_NAMESPACE="builder")
REQ_TEXT = "Compare my products by price per category"


@dataclass
class Ctx:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    gate: ApprovalGate
    users: dict[str, User] = field(default_factory=dict)

    async def sql(self, stmt: str, **params: Any) -> Any:
        async with self.maker() as db, db.begin():
            r = await db.execute(text(stmt), params)
            return r.all() if r.returns_rows else []

    async def proposal(self, pid: uuid.UUID) -> BuilderWorkflowProposal:
        async with self.maker() as db:
            row = await db.get(BuilderWorkflowProposal, pid)
            assert row is not None
            return row

    async def request(self, rid: uuid.UUID) -> ApprovalRequest:
        async with self.maker() as db:
            row = await db.get(ApprovalRequest, rid)
            assert row is not None
            return row

    async def count(self, model: Any, *where: Any) -> int:
        async with self.maker() as db:
            return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


@pytest.fixture
async def ctx(db_clean: str, settings: Settings) -> AsyncIterator[Ctx]:
    engine = create_async_engine(db_clean, pool_size=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    catalogue.install(None)  # the real built-in catalogue
    s = tuned(settings)
    c = Ctx(maker, s, ApprovalGate(maker, s))
    async with maker() as db, db.begin():
        admin_role = await db.scalar(select(Role.id).where(Role.name == ROLE_ADMIN))
        for who, role in (("admin_a", admin_role), ("admin_b", admin_role), ("user", 2),
                          ("other", 2)):  # fmt: skip
            u = User(email=f"{who}@test.local", password_hash=hash_password(PASSWORD), role_id=role)
            db.add(u)
            await db.flush()
            c.users[who] = u
    async with maker() as db:
        await registry.sync_catalogue(db, catalogue.current().specs(), actor="test")
        await db.commit()
    lifecycle.register_builder_approvals()
    registry.register_plugin_approvals()
    try:
        yield c
    finally:
        await discord.drain()
        catalogue.install(None)
        await engine.dispose()


# --- helpers ----------------------------------------------------------------------------------


def demo_definition(draft_id: str = "draft.products") -> dict[str, Any]:
    d = json.loads(json.dumps(demos.DEFINITIONS_V2[demos.PRODUCTS_V2]))
    d["id"] = draft_id
    return canonical_v2(WorkflowDefinitionV2.model_validate(d))


async def make_requirement(c: Ctx, owner: User, text_: str = REQ_TEXT) -> uuid.UUID:
    async with c.maker() as db, db.begin():
        r = BuilderRequirement(
            owner_user_id=owner.id,
            idempotency_key=uuid.uuid4().hex,
            request_digest=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            text=text_,
            params={},
            ai_mode="off",
            requirement_key=hashlib.sha256(text_.lower().encode()).hexdigest(),
            outcome="compose",
            resolution={"outcome": "compose"},
        )
        db.add(r)
        await db.flush()
        return r.id


async def make_proposal(
    c: Ctx,
    owner: User,
    requirement_id: uuid.UUID | None = None,
    *,
    revision: int = 1,
    status: str = "valid",
    origin: str = "compose",
    definition: dict[str, Any] | None = None,
) -> uuid.UUID:
    requirement_id = requirement_id or await make_requirement(c, owner)
    d = definition or demo_definition(f"draft.products_r{revision}")
    async with c.maker() as db, db.begin():
        p = BuilderWorkflowProposal(
            requirement_id=requirement_id,
            owner_user_id=owner.id,
            revision=revision,
            origin=origin,
            definition=d,
            definition_sha256=digest(d),
            compile={"ok": True, "problems": [], "blocked_steps": []},
            status=status,
        )
        db.add(p)
        await db.flush()
        return p.id


async def submit(c: Ctx, pid: uuid.UUID, who: str = "user") -> ApprovalRequest:
    async with c.maker() as db, db.begin():
        p = await db.get(BuilderWorkflowProposal, pid)
        assert p is not None
        return await lifecycle.submit_workflow(
            db, c.gate, p, requested_by=c.users[who], client=CLIENT, settings=c.settings,
            builder=BUILDER,
        )  # fmt: skip


async def approve(c: Ctx, rid: uuid.UUID, who: str = "admin_a") -> ApprovalRequest:
    return await c.gate.approve(rid, c.users[who], PASSWORD, deps={}, client=CLIENT)


def exec_ctx(c: Ctx, who: str = "admin_a") -> ExecContext:
    return ExecContext(c.maker, c.settings, {}, c.users[who].id, CLIENT)


async def first_pin(c: Ctx) -> tuple[str, str]:
    ref = demo_definition()["steps"][0]["plugin"]
    return registry.parse_ref(ref)


# --- builder.workflow: the complete approval flow ---------------------------------------------


async def test_kind_registered_and_policy_seeded(ctx: Ctx) -> None:
    from app.services.approvals import REGISTRY, load_policy

    lifecycle.register_builder_approvals()  # idempotent
    assert REGISTRY.get(lifecycle.KIND_WORKFLOW) is not None
    async with ctx.maker() as db:
        for kind in (lifecycle.KIND_WORKFLOW, registry.APPROVAL_KIND):
            pol = await load_policy(db, kind)
            assert pol.kind_pattern == kind
            assert pol.allow_self_approval is False and pol.require_reauth is True
            assert pol.risk_level == "high"


async def test_submit_approve_publish(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    assert req.status == "pending" and req.kind == "builder.workflow"
    assert req.target == f"proposal:{pid}"
    assert req.requested_by == ctx.users["user"].id
    wid = req.payload["workflow_id_to_publish"]
    assert wid.startswith("builder.compare_my_products_by_price_per_category_")
    assert wid.endswith(pid.hex[:6]) and len(wid) <= 100
    assert set(req.payload) >= {
        "proposal_id", "requirement_id", "owner_user_id", "definition_sha256", "plan_sha256",
        "workflow_id_to_publish",
    }  # fmt: skip
    assert req.policy["allow_self_approval"] is False
    p = await ctx.proposal(pid)
    assert p.status == "submitted" and p.approval_request_id == req.id

    # The bound artifacts: exactly four names, the definition under its publish id.
    async with ctx.maker() as db:
        arts = {
            a.name: a
            for a in (
                await db.scalars(
                    select(ApprovalArtifact).where(ApprovalArtifact.request_id == req.id)
                )
            ).all()
        }
    assert sorted(arts) == ["definition", "permissions", "plan", "side_effects"]
    bound_def = json.loads(arts["definition"].content)
    assert bound_def["id"] == wid
    plan = json.loads(arts["plan"].content)
    assert set(plan) == {"definition_sha256", "plan_sha256", "pins"}
    assert plan["definition_sha256"] == req.payload["definition_sha256"]
    assert all({"checksum", "closure_checksum"} <= set(v) for v in plan["pins"].values())
    assert json.loads(arts["permissions"].content) == sorted(
        json.loads(arts["permissions"].content)
    )
    assert set(json.loads(arts["side_effects"].content)) == {s["key"] for s in bound_def["steps"]}

    # A plain user cannot be counted; the owner cannot approve; an admin with password can.
    done = await approve(ctx, req.id, "admin_a")
    assert done.status == "executed", done.result
    assert done.result["workflow_id"] == wid and done.result["created"] is True
    p = await ctx.proposal(pid)
    assert p.status == "published"
    assert p.published_workflow_id == wid and p.published_version == 1
    async with ctx.maker() as db:
        v = await db.scalar(
            select(OrchWorkflowVersion).where(OrchWorkflowVersion.workflow_id == wid)
        )
        assert v is not None and v.version == 1
        assert v.sha256 == req.payload["definition_sha256"]
        assert v.plan_sha256 == req.payload["plan_sha256"]
        m = (
            await db.scalars(
                select(BuilderRequirementMapping).where(
                    BuilderRequirementMapping.workflow_id == wid
                )
            )
        ).all()
        r = await db.get(BuilderRequirement, p.requirement_id)
    assert len(m) == 1 and m[0].workflow_version == 1 and m[0].source_proposal_id == pid
    assert r is not None and m[0].requirement_key == r.requirement_key

    # The published version is immutable.
    with pytest.raises(DBAPIError):
        await ctx.sql(
            "UPDATE orch.workflow_versions SET definition = '{}'::jsonb WHERE workflow_id = :w",
            w=wid,
        )
    # Single use: a second approval is refused by the gate.
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id, "admin_b")
    assert exc.value.code == "approval_already_used"

    # The executor is idempotent: re-running it publishes nothing new.
    again = await lifecycle._execute(exec_ctx(ctx), await ctx.request(req.id))
    assert again == {"proposal_id": str(pid), "workflow_id": wid, "version": 1, "created": False}
    assert await ctx.count(OrchWorkflowVersion, OrchWorkflowVersion.workflow_id == wid) == 1
    assert await ctx.count(BuilderRequirementMapping) == 1

    # A published proposal cannot be submitted again.
    with pytest.raises(lifecycle.LifecycleError) as lexc:
        await submit(ctx, pid)
    assert lexc.value.code == "proposal_not_submittable"


async def test_self_approval_refused_under_policy(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["admin_a"])
    req = await submit(ctx, pid, "admin_a")
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id, "admin_a")
    assert exc.value.status == 403 and exc.value.code == "self_approval_not_allowed"
    assert (await ctx.request(req.id)).status == "pending"
    assert (await approve(ctx, req.id, "admin_b")).status == "executed"


async def test_wrong_password_is_refused(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    with pytest.raises(ApprovalError) as exc:
        await ctx.gate.approve(req.id, ctx.users["admin_a"], "wrong", deps={}, client=CLIENT)
    assert exc.value.code == "reauth_failed"
    with pytest.raises(ApprovalError) as exc:
        await ctx.gate.approve(req.id, ctx.users["admin_a"], None, deps={}, client=CLIENT)
    assert exc.value.code == "reauth_required"
    assert (await ctx.proposal(pid)).status == "submitted"


async def test_deny_and_expiry_reject(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    await ctx.gate.deny(req.id, ctx.users["admin_a"], client=CLIENT, reason="no")
    p = await ctx.proposal(pid)
    assert p.status == "rejected" and p.published_workflow_id is None
    assert await ctx.count(OrchWorkflowVersion) == 0

    pid2 = await make_proposal(ctx, ctx.users["user"])
    req2 = await submit(ctx, pid2)
    await ctx.sql(
        "UPDATE audit.approval_requests SET expires_at = now() - interval '1 minute' WHERE id = :i",
        i=req2.id,
    )
    async with ctx.maker() as db, db.begin():
        assert await ctx.gate.expire_due(db) == 1
    assert (await ctx.proposal(pid2)).status == "rejected"
    assert await ctx.count(OrchWorkflowVersion) == 0


async def test_only_owner_and_only_valid(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await submit(ctx, pid, "other")
    assert exc.value.status == 404
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await submit(ctx, pid, "admin_a")  # admins act through approvals, not as owners
    assert exc.value.status == 404
    for status in ("invalid", "blocked", "published", "superseded", "rejected"):
        bad = await make_proposal(ctx, ctx.users["user"], status=status)
        with pytest.raises(lifecycle.LifecycleError) as exc:
            await submit(ctx, bad)
        assert exc.value.code == "proposal_not_submittable", status
    reuse = await make_proposal(ctx, ctx.users["user"], origin="reuse")
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await submit(ctx, reuse)
    assert exc.value.code == "reuse_needs_no_approval"
    assert await ctx.count(ApprovalRequest) == 0


async def test_drift_disabled_plugin_invalidates(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    plugin_id, version = await first_pin(ctx)
    async with ctx.maker() as db, db.begin():
        await registry.transition(
            db, plugin_id, version, Lifecycle.disabled, actor="test", reason="drift test"
        )
    detail = await ctx.gate.detail(req.id, deps={}, check_drift=True)
    assert detail.drift.status == "drifted"
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id)
    assert exc.value.code == "approval_invalidated"
    assert (await ctx.request(req.id)).status == "invalidated"
    p = await ctx.proposal(pid)
    assert p.status == "invalidated" and p.published_workflow_id is None
    assert await ctx.count(OrchWorkflowVersion) == 0
    assert await ctx.count(BuilderRequirementMapping) == 0
    # A proposal whose pins no longer compile cannot even be filed.
    pid2 = await make_proposal(ctx, ctx.users["user"])
    with pytest.raises(lifecycle.LifecycleError) as lexc:
        await submit(ctx, pid2)
    assert lexc.value.code == "proposal_not_compilable"


async def test_drift_revoked_plugin_invalidates(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    plugin_id, version = await first_pin(ctx)
    async with ctx.maker() as db, db.begin():
        await registry.transition(
            db, plugin_id, version, Lifecycle.revoked, actor="test", reason="revoke test"
        )
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id)
    assert exc.value.code == "approval_invalidated"
    assert (await ctx.proposal(pid)).status == "invalidated"
    assert await ctx.count(OrchWorkflowVersion) == 0


async def test_tampered_artifact_row_invalidates(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    # Somebody rewrites the stored permissions artifact (say, to hide a permission).
    await ctx.sql(
        "UPDATE audit.approval_artifacts SET content = '[]', sha256 = :s "
        "WHERE request_id = :i AND name = 'permissions'",
        s=hashlib.sha256(b'["x"]').hexdigest(),
        i=req.id,
    )
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id)
    assert exc.value.code == "approval_invalidated"
    assert (await ctx.proposal(pid)).status == "invalidated"
    assert await ctx.count(OrchWorkflowVersion) == 0


async def test_forged_status_update_refused(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    # Write `approved` straight into the row, past the gate.
    await ctx.sql(
        "UPDATE audit.approval_requests SET status = 'approved', received_approvals = 1 "
        "WHERE id = :i",
        i=req.id,
    )
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id)
    assert exc.value.code == "approval_already_used"
    forged = await ctx.request(req.id)
    with pytest.raises(lifecycle.LifecycleError) as lexc:
        await lifecycle._execute(exec_ctx(ctx), forged)
    assert lexc.value.code == "approval_not_verified"
    assert "no approval was recorded through the gate" in lexc.value.message
    # ...and a forged `approved` event breaks the hash chain.
    async with ctx.maker() as db, db.begin():
        db.add(
            ApprovalEvent(
                request_id=req.id, event="approved", actor=ctx.users["admin_a"].id,
                details={}, at=datetime.now(UTC), prev_hash=forged.event_head_hash,
                hash="f" * 64,
            )
        )  # fmt: skip
    with pytest.raises(lifecycle.LifecycleError) as lexc:
        await lifecycle._execute(exec_ctx(ctx), forged)
    assert "approval event chain broken" in lexc.value.message
    assert (await ctx.proposal(pid)).status == "submitted"
    assert await ctx.count(OrchWorkflowVersion) == 0


async def test_forged_request_row_refused(ctx: Ctx) -> None:
    """A request inserted directly (never filed through the gate), with artifact rows that
    even match the recomputed artifacts: the executor still refuses."""
    pid = await make_proposal(ctx, ctx.users["user"])
    wid = lifecycle.publish_workflow_id("builder", REQ_TEXT, pid)
    rid = uuid.uuid4()
    async with ctx.maker() as db, db.begin():
        p = await db.get(BuilderWorkflowProposal, pid)
        assert p is not None
        _, arts = await lifecycle._publish_definition(db, p, wid, ctx.settings)
        shas = {k: str(artifact_sha256(v)) for k, v in arts.items()}
        db.add(
            ApprovalRequest(
                id=rid, kind="builder.workflow", target=f"proposal:{pid}",
                payload={"proposal_id": str(pid), "owner_user_id": str(p.owner_user_id),
                         "workflow_id_to_publish": wid},
                artifact_sha256=combined_sha256(shas), status="approved",
                requested_by=ctx.users["user"].id, decided_by=ctx.users["admin_a"].id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                required_approvals=1, received_approvals=1,
            )
        )  # fmt: skip
        await db.flush()
        for name, sha in shas.items():
            db.add(ApprovalArtifact(request_id=rid, name=name, sha256=sha, size=1))
        p.status = "submitted"  # status columns are writable by the app role
        p.approval_request_id = rid
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await lifecycle._execute(exec_ctx(ctx), await ctx.request(rid))
    assert exc.value.code == "approval_not_verified"
    assert "not filed through the gate" in exc.value.message
    assert await ctx.count(OrchWorkflowVersion) == 0


async def test_executor_refuses_wrong_proposal_state(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    req = await submit(ctx, pid)
    await ctx.sql("UPDATE builder.workflow_proposals SET status = 'rejected' WHERE id = :i", i=pid)
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await lifecycle._execute(exec_ctx(ctx), await ctx.request(req.id))
    assert exc.value.code == "proposal_not_submitted"
    # Through the gate the changed state is drift: invalidated, nothing runs.
    with pytest.raises(ApprovalError) as aexc:
        await approve(ctx, req.id)
    assert aexc.value.code == "approval_invalidated"
    assert (await ctx.proposal(pid)).status == "rejected"  # not overwritten
    assert await ctx.count(OrchWorkflowVersion) == 0


async def test_proposal_content_immutable(ctx: Ctx) -> None:
    pid = await make_proposal(ctx, ctx.users["user"])
    with pytest.raises(DBAPIError):
        await ctx.sql(
            "UPDATE builder.workflow_proposals SET definition = '{}'::jsonb WHERE id = :i", i=pid
        )
    with pytest.raises(DBAPIError):
        await ctx.sql(
            "UPDATE builder.workflow_proposals SET definition_sha256 = :s WHERE id = :i",
            s="0" * 64,
            i=pid,
        )
    req = await submit(ctx, pid)
    await approve(ctx, req.id)
    with pytest.raises(DBAPIError):  # a published proposal keeps its published version
        await ctx.sql(
            "UPDATE builder.workflow_proposals SET published_version = 2 WHERE id = :i", i=pid
        )


async def test_supersede_pending_revision(ctx: Ctx) -> None:
    owner = ctx.users["user"]
    rid = await make_requirement(ctx, owner)
    p1 = await make_proposal(ctx, owner, rid, revision=1)
    req1 = await submit(ctx, p1)
    # A user revision (different title -> a different definition).
    d2 = demo_definition("draft.products_r2")
    d2["title"] = "Parallel product comparison (edited)"
    p2 = await make_proposal(ctx, owner, rid, revision=2, origin="edit", definition=d2)
    req2 = await submit(ctx, p2)
    assert (await ctx.proposal(p1)).status == "superseded"
    assert (await ctx.request(req1.id)).status == "pending"  # see the module report
    detail = await ctx.gate.detail(req1.id, deps={}, check_drift=True)
    assert detail.drift.status == "drifted"
    with pytest.raises(lifecycle.LifecycleError) as lexc:
        await lifecycle._execute(exec_ctx(ctx), await ctx.request(req1.id))
    assert lexc.value.code == "proposal_not_submitted"
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req1.id)
    assert exc.value.code == "approval_invalidated"
    assert (await ctx.proposal(p1)).status == "superseded"  # not overwritten by on_status
    assert await ctx.count(OrchWorkflowVersion) == 0
    done = await approve(ctx, req2.id)
    assert done.status == "executed"
    p2row = await ctx.proposal(p2)
    assert p2row.status == "published"
    assert p2row.published_workflow_id == lifecycle.publish_workflow_id("builder", REQ_TEXT, p2)
    # An older revision cannot be filed while a newer one is pending.
    p3 = await make_proposal(ctx, owner, rid, revision=3)
    p4 = await make_proposal(ctx, owner, rid, revision=4)
    await submit(ctx, p4)
    with pytest.raises(lifecycle.LifecycleError) as lexc:
        await submit(ctx, p3)
    assert lexc.value.code == "newer_revision_pending"


def test_workflow_id_derivation() -> None:
    pid = uuid.UUID("abcdef01-2345-6789-abcd-ef0123456789")
    assert lifecycle.publish_workflow_id("builder", "Hello, World!", pid) == (
        "builder.hello_world_abcdef"
    )
    assert lifecycle.publish_workflow_id("builder", "123 ### ", pid) == "builder.workflow_abcdef"
    long = lifecycle.publish_workflow_id("builder", "word " * 100, pid)
    assert len(long) <= 100 and lifecycle.WORKFLOW_ID_RE.match(long)


# --- generated plugins ------------------------------------------------------------------------

PLUGIN_SRC = """\
def run(input, config):
    return {"words": len(input["text"].split())}
"""
OBJ = {"type": "object", "additionalProperties": False}


def gen_manifest(**kw: Any) -> dict[str, Any]:
    m: dict[str, Any] = {
        "plugin_id": "gen.text_wordcount",
        "version": "0.1.0",
        "name": "Word count",
        "description": "Counts words.",
        "category": "text",
        "capabilities": ["text.count"],
        "entrypoint": "plugin:run",
        "input_schema": {**OBJ, "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "output_schema": {**OBJ, "properties": {"words": {"type": "integer"}}},
        "trust": "untrusted",
        "creation_method": "ai_generated",
        "author": "aureon-builder",
        "tests": [{"name": "two_words", "input": {"text": "a b"}, "expect": {"words": 2}}],
    }
    m.update(kw)
    return m


def report_for(sha: str, *, passed: bool = True) -> dict[str, Any]:
    r = StaticReport(
        bundle_sha256=sha,
        checks=[{"name": "syntax", "status": "pass" if passed else "fail"}],
        passed=passed,
        digest="",
    )
    body = r.model_dump(mode="json", exclude={"digest"})
    return {**body, "digest": digest(body)}


def verify_report(r: StaticReport) -> bool:  # stands in for Workstream D's verifier
    body = r.model_dump(mode="json", exclude={"digest"})
    return digest(body) == r.digest


async def make_plugin_proposal(
    c: Ctx,
    owner: User,
    *,
    files: dict[str, str] | None = None,
    manifest: dict[str, Any] | None = None,
    stage: str = "static_passed",
    report: dict[str, Any] | bool | None = True,
) -> uuid.UUID:
    rid = await make_requirement(c, owner, "count the words of a text")
    m = manifest or gen_manifest()
    b = validation.build_bundle(m, files or {"plugin.py": PLUGIN_SRC}, "")
    data = b.to_bytes()
    spec = {"plugin_id": m["plugin_id"], "version": m["version"], "gap_key": "word_count"}
    async with c.maker() as db, db.begin():
        row = BuilderPluginProposal(
            requirement_id=rid,
            owner_user_id=owner.id,
            gap_key="word_count",
            revision=1,
            spec=spec,
            spec_sha256=digest(spec),
            files=dict(b.files),
            manifest=b.manifest.model_dump(mode="json"),
            bundle=data,
            bundle_sha256=b.sha256,
            provenance={"generator_version": "1"},
            static_report=report_for(b.sha256) if report is True else (report or None),
            stage=stage,
        )
        db.add(row)
        await db.flush()
        return row.id


async def register(c: Ctx, ppid: uuid.UUID, *, who: str = "admin_a", is_admin: bool = True) -> Any:
    async with c.maker() as db, db.begin():
        p = await db.get(BuilderPluginProposal, ppid)
        assert p is not None
        return await lifecycle.register_plugin_draft(
            db, p, actor=f"user:{c.users[who].id}", actor_user_id=c.users[who].id,
            client=CLIENT, settings=c.settings, is_admin=is_admin, verify_report=verify_report,
        )  # fmt: skip


async def test_register_plugin_draft_admin_only(ctx: Ctx) -> None:
    ppid = await make_plugin_proposal(ctx, ctx.users["user"])
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await register(ctx, ppid, who="user", is_admin=False)
    assert exc.value.status == 403 and exc.value.code == "admin_required"
    async with ctx.maker() as db:
        assert await registry.get_version(db, "gen.text_wordcount", "0.1.0") is None


async def test_register_plugin_draft_and_stages(ctx: Ctx) -> None:
    ppid = await make_plugin_proposal(ctx, ctx.users["user"])
    row = await register(ctx, ppid)
    assert (row.trust, row.creation_method, row.execution_mode, row.lifecycle) == (
        "untrusted", "ai_generated", "sandbox", "draft",
    )  # fmt: skip
    async with ctx.maker() as db:
        p = await db.get(BuilderPluginProposal, ppid)
        assert p is not None
        v = await registry.get_version(db, "gen.text_wordcount", "0.1.0")
    assert p.registry_plugin_id == "gen.text_wordcount" and p.registry_version == "0.1.0"
    assert p.stage == "sandbox_validation_pending"
    assert v is not None and v.artifact_sha256 == p.bundle_sha256
    for available in (False, True):  # a draft never passes without real evidence
        assert (
            lifecycle.plugin_stage(p, v, sandbox_available=available)
            is PluginStage.sandbox_validation_pending
        )
    again = await register(ctx, ppid)  # idempotent
    assert again.id == row.id
    with pytest.raises(DBAPIError):  # the registration link is set once
        await ctx.sql(
            "UPDATE builder.plugin_proposals SET registry_version = '0.2.0' WHERE id = :i",
            i=ppid,
        )

    # No sandbox: validation fails closed, the draft stays a draft.
    async with ctx.maker() as db:
        v2, evidence = await registry.validate(
            db, "gen.text_wordcount", "0.1.0", ctx=validation.ValidationContext(runner=None),
            actor="test",
        )  # fmt: skip
        await db.commit()
    assert evidence["passed"] is False
    tests_check = next(c for c in evidence["checks"] if c["name"] == "tests")
    assert tests_check["status"] == "failed"
    assert "sandbox unavailable" in tests_check["problems"][0]
    assert v2.lifecycle == "draft"
    assert lifecycle.plugin_stage(p, v2, sandbox_available=False) is (
        PluginStage.sandbox_validation_pending
    )

    # So it can never reach an approval request the registry files...
    async with ctx.maker() as db:
        with pytest.raises(registry.IllegalLifecycleMove) as mexc:
            await registry.request_approval(
                db, ctx.gate, "gen.text_wordcount", "0.1.0",
                requested_by=ctx.users["admin_a"].id, client=CLIENT,
            )  # fmt: skip
        await db.rollback()
    assert mexc.value.code == "not_validated"
    # ...nor activation.
    async with ctx.maker() as db:
        v3 = await registry.get_version(db, "gen.text_wordcount", "0.1.0")
        assert v3 is not None
        problems = await registry.activation_problems(db, v3)
        assert "no approval request" in problems
        assert any("check tests not passed" in x for x in problems)
        with pytest.raises(registry.IllegalLifecycleMove):
            await registry.transition(
                db, "gen.text_wordcount", "0.1.0", Lifecycle.active, actor="test", reason="x"
            )
        await db.rollback()


async def test_plugin_version_approval_self_and_draft(ctx: Ctx) -> None:
    """A plugin.version request filed by hand on the draft: the requester cannot approve it,
    and another admin's approval cannot approve a draft either (the executor's lifecycle move
    is illegal), so it ends `failed` and the version stays a draft."""
    ppid = await make_plugin_proposal(ctx, ctx.users["user"])
    row = await register(ctx, ppid)
    async with ctx.maker() as db, db.begin():
        v = await registry.get_version(db, row.plugin_id, row.version)
        assert v is not None
        req = await ctx.gate.request(
            registry.APPROVAL_KIND, f"{v.plugin_id}@{v.version}",
            {"plugin_id": v.plugin_id, "version": v.version, "artifact_sha256": v.artifact_sha256,
             "evidence_digest": None},
            None, artifacts=await registry._approval_artifacts(db, v),
            requested_by=ctx.users["admin_a"].id, client=CLIENT, db=db,
        )  # fmt: skip
    with pytest.raises(ApprovalError) as exc:
        await approve(ctx, req.id, "admin_a")
    assert exc.value.status == 403 and exc.value.code == "self_approval_not_allowed"
    done = await approve(ctx, req.id, "admin_b")
    assert done.status == "failed"
    async with ctx.maker() as db:
        v = await registry.get_version(db, row.plugin_id, row.version)
        assert v is not None and v.lifecycle == "draft"
        assert await registry.activation_problems(db, v)


async def test_changed_bundle_conflicts(ctx: Ctx) -> None:
    ppid = await make_plugin_proposal(ctx, ctx.users["user"])
    await register(ctx, ppid)
    changed = {"plugin.py": PLUGIN_SRC + "\n# changed\n"}
    b = validation.build_bundle(gen_manifest(), changed, "")
    async with ctx.maker() as db:
        with pytest.raises(registry.VersionConflict):
            await registry.import_bundle(db, b, actor="test")
        await db.rollback()
    ppid2 = await make_plugin_proposal(ctx, ctx.users["user"], files=changed)
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await register(ctx, ppid2)
    assert exc.value.code == "version_conflict"
    async with ctx.maker() as db:
        p2 = await db.get(BuilderPluginProposal, ppid2)
        assert p2 is not None and p2.registry_plugin_id is None


async def test_register_refuses_unverified_or_unsafe(ctx: Ctx) -> None:
    # Not static_passed.
    failed = await make_plugin_proposal(ctx, ctx.users["user"], stage="static_failed", report=None)
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await register(ctx, failed)
    assert exc.value.code == "not_static_passed"
    # A stored report cannot be swapped afterwards (set once, migration 0051 trigger).
    ppid = await make_plugin_proposal(ctx, ctx.users["user"])
    with pytest.raises(DBAPIError, match="immutable"):
        async with ctx.maker() as db, db.begin():
            p = await db.get(BuilderPluginProposal, ppid)
            assert p is not None
            p.static_report = {**p.static_report, "digest": "0" * 64}
    # A report whose digest does not verify (forged at insert time).
    files = {"plugin.py": PLUGIN_SRC}
    sha = validation.build_bundle(gen_manifest(), files, "").sha256
    ppid = await make_plugin_proposal(
        ctx, ctx.users["user"], report={**report_for(sha), "digest": "0" * 64}
    )
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await register(ctx, ppid)
    assert exc.value.code == "static_report_invalid"
    # A report for another bundle.
    ppid = await make_plugin_proposal(ctx, ctx.users["user"], report=report_for("1" * 64))
    with pytest.raises(lifecycle.LifecycleError) as exc:
        await register(ctx, ppid)
    assert exc.value.code == "bundle_mismatch"
    # A manifest that is not the server-built generated-plugin manifest.
    unsafe: list[dict[str, Any]] = [
        {"trust": "reviewed"},
        {"creation_method": "imported"},
        {"permissions": ["x.read"]},
        {"network": "allowlist"},
        {"filesystem": "scratch"},
    ]
    for over in unsafe:
        m = gen_manifest(**over)
        if "network" in over:
            m["network_hosts"] = ["example.com"]
        ppid = await make_plugin_proposal(ctx, ctx.users["user"], manifest=m)
        with pytest.raises(lifecycle.LifecycleError) as exc:
            await register(ctx, ppid)
        assert exc.value.code == "manifest_not_allowed", over
    async with ctx.maker() as db:
        assert await registry.get_version(db, "gen.text_wordcount", "0.1.0") is None


def test_plugin_stage_mapping() -> None:
    def prop(**kw: Any) -> Any:
        base = dict(stage="spec_ready", files=None, static_report=None, error_code=None,
                    registry_plugin_id=None, registry_version=None)  # fmt: skip
        base.update(kw)
        return SimpleNamespace(**base)

    st = lifecycle.plugin_stage
    assert st(prop(), None, sandbox_available=False) is PluginStage.spec_ready
    assert st(prop(error_code="invalid_output"), None, sandbox_available=False) is (
        PluginStage.generation_failed
    )
    files = {"plugin.py": "x"}
    assert st(prop(files=files), None, sandbox_available=False) is PluginStage.generated
    assert st(prop(files=files, static_report={"passed": False}), None,
              sandbox_available=False) is PluginStage.static_failed  # fmt: skip
    assert st(prop(files=files, static_report={"passed": True}), None,
              sandbox_available=True) is PluginStage.static_passed  # fmt: skip
    reg = {"files": files, "static_report": {"passed": True},
           "registry_plugin_id": "gen.x", "registry_version": "0.1.0"}  # fmt: skip
    assert st(prop(**reg), None, sandbox_available=False) is PluginStage.draft_registered
    expect = {
        "draft": PluginStage.sandbox_validation_pending,
        "validated": PluginStage.sandbox_validation_passed,
        "pending_approval": PluginStage.approval_pending,
        "approved": PluginStage.approved,
        "active": PluginStage.active,
        "disabled": PluginStage.disabled,
        "deprecated": PluginStage.deprecated,
        "revoked": PluginStage.revoked,
    }
    for lc, stage in expect.items():
        v = SimpleNamespace(plugin_id="gen.x", version="0.1.0", lifecycle=lc)
        for available in (False, True):
            assert st(prop(**reg), v, sandbox_available=available) is stage, lc
    other = SimpleNamespace(plugin_id="gen.y", version="0.1.0", lifecycle="active")
    assert st(prop(**reg), other, sandbox_available=True) is PluginStage.draft_registered
    for terminal in ("rejected", "superseded"):
        assert st(prop(stage=terminal, **{k: v for k, v in reg.items()}), None,
                  sandbox_available=True) is PluginStage(terminal)  # fmt: skip


async def test_sandbox_status(settings: Settings) -> None:
    class Runner:
        def __init__(self, iso: Isolation | None) -> None:
            self.iso = iso

        async def available_isolation(self) -> Isolation | None:
            return self.iso

    off = settings.model_copy(update={"SANDBOX_ENABLED": False})
    on = settings.model_copy(update={"SANDBOX_ENABLED": True})
    s = await lifecycle.sandbox_status(SimpleNamespace(), off)
    assert s == {"available": False, "reason": "sandbox_disabled: SANDBOX_ENABLED is false"}
    s = await lifecycle.sandbox_status(SimpleNamespace(sandbox_runner=Runner(Isolation.runsc)), off)
    assert s["available"] is False
    s = await lifecycle.sandbox_status(SimpleNamespace(), on)
    assert s == {"available": False, "reason": "sandbox_runner_not_configured"}
    s = await lifecycle.sandbox_status(SimpleNamespace(sandbox_runner=Runner(None)), on)
    assert s["available"] is False and s["reason"].startswith("isolation_unavailable")
    s = await lifecycle.sandbox_status(
        SimpleNamespace(sandbox_runner=Runner(Isolation.runc_hardened)), on
    )
    assert s["available"] is False and "runc_hardened available" in s["reason"]
    s = await lifecycle.sandbox_status(SimpleNamespace(sandbox_runner=Runner(Isolation.runsc)), on)
    assert s == {"available": True, "reason": "runsc"}
    # This environment's own settings: unavailable.
    real = await lifecycle.sandbox_status(SimpleNamespace(), settings)
    assert real["available"] is False
