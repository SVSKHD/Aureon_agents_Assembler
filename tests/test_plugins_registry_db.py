# ruff: noqa: F811  (the shared `pctx` fixture is imported, then requested by name)
"""Plugin registry against the database: idempotent and concurrent registration, checksum
conflicts, immutability (service + trigger), lifecycle moves and audit trail, revoked versions,
discovery over real rows."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.models.auth import AuditEvent
from app.models.plugins import Plugin, PluginVersion
from app.plugins import discovery, registry
from app.plugins.contract import Lifecycle, PermissionContext
from tests import test_plugins_kit as kit
from tests.test_plugins_kit import Ctx, pctx  # noqa: F401  (fixture)

pytestmark = pytest.mark.db


async def _count(ctx: Ctx, model: type, **where: str) -> int:
    async with ctx.maker() as db:
        stmt = select(func.count()).select_from(model)
        for k, v in where.items():
            stmt = stmt.where(getattr(model, k) == v)
        return int(await db.scalar(stmt) or 0)


async def test_registration_is_idempotent(pctx: Ctx) -> None:
    n = await _count(pctx, PluginVersion)
    assert n == len(kit.ALL)
    async with pctx.maker() as db:
        report = await registry.sync_catalogue(db, kit.ALL, actor="test")
        await db.commit()
    assert report.inserted == [] and len(report.unchanged) == len(kit.ALL)
    assert await _count(pctx, PluginVersion) == n
    # One lifecycle audit event per version, written only by the inserting sync.
    async with pctx.maker() as db:
        events = await db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.event_type.like("plugin_lifecycle_%"))
        )
    assert events == len(kit.ALL)


async def test_concurrent_registration_writes_exactly_one_row_per_version(pctx: Ctx) -> None:
    fresh = [replace(s, version="9.0.0") for s in (kit.UPPER, kit.COUNT, kit.SUM)]

    async def one() -> registry.SyncReport:
        async with pctx.maker() as db:
            r = await registry.sync_catalogue(db, fresh, actor="race")
            await db.commit()
            return r

    reports = await asyncio.gather(*(one() for _ in range(10)))
    async with pctx.maker() as db:
        rows = (
            await db.execute(
                select(PluginVersion.plugin_id, func.count())
                .where(PluginVersion.version == "9.0.0")
                .group_by(PluginVersion.plugin_id)
            )
        ).all()
    assert sorted(rows) == [("test.math.sum", 1), ("test.text.count", 1), ("test.text.upper", 1)]
    assert sum(len(r.inserted) for r in reports) == 3  # each version inserted by one caller


async def test_changed_code_under_a_published_version_is_refused(pctx: Ctx) -> None:
    tampered = replace(kit.UPPER, handler=kit.upper_v2)  # same id@version, other code
    async with pctx.maker() as db:
        before = await db.scalar(
            select(PluginVersion.checksum).where(PluginVersion.plugin_id == "test.text.upper",
                                                 PluginVersion.version == "1.0.0")
        )  # fmt: skip
        with pytest.raises(registry.VersionConflict) as err:
            await registry.sync_catalogue(db, [tampered, kit.COUNT], actor="test")
        assert err.value.refs == ["test.text.upper@1.0.0"]
        assert err.value.report.unchanged == ["test.text.count@1.0.0"]
        await db.commit()
    async with pctx.maker() as db:
        after = await db.scalar(
            select(PluginVersion.checksum).where(PluginVersion.plugin_id == "test.text.upper",
                                                 PluginVersion.version == "1.0.0")
        )  # fmt: skip
    assert after == before


async def test_versions_are_immutable_in_the_database(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        with pytest.raises(DBAPIError, match="immutable"):
            await db.execute(
                update(PluginVersion)
                .where(PluginVersion.plugin_id == "test.text.upper")
                .values(timeout_seconds=5)
            )
        await db.rollback()
        with pytest.raises(DBAPIError, match="immutable"):
            await db.execute(text("DELETE FROM plugins.plugin_versions"))
        await db.rollback()


async def test_builtins_are_active_with_evidence_and_generated_ones_are_drafts(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        upper = await registry.get_version(db, "test.text.upper", "1.0.0")
        draft = await registry.get_version(db, "test.generated.summarise", "0.1.0")
        plugin = await db.get(Plugin, "test.text.upper")
    assert upper is not None and draft is not None and plugin is not None
    assert upper.lifecycle == "active"
    assert upper.test_evidence["test_refs"] == ["tests/test_plugins_executor_db.py"]
    assert draft.lifecycle == "draft" and draft.test_evidence == {}
    # the plugin row shows its highest version's identity
    assert plugin.name == kit.UPPER_V2.name


async def test_lifecycle_moves_are_enforced_and_audited(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        with pytest.raises(registry.IllegalLifecycleMove) as err:
            await registry.transition(
                db, "test.generated.summarise", "0.1.0", Lifecycle.active, actor="t", reason="x"
            )
        assert err.value.code == "illegal_lifecycle_move"
        await db.rollback()
        await registry.transition(
            db, "test.generated.summarise", "0.1.0", Lifecycle.validated, actor="t", reason="ok"
        )
        await registry.transition(
            db, "test.generated.summarise", "0.1.0", Lifecycle.approved, actor="t", reason="ok"
        )
        with pytest.raises(registry.IllegalLifecycleMove) as err2:
            await registry.transition(
                db, "test.generated.summarise", "0.1.0", Lifecycle.active, actor="t", reason="x"
            )
        assert err2.value.code == "no_test_evidence"
        await db.rollback()
        await registry.transition(
            db, "test.text.count", "1.0.0", Lifecycle.deprecated, actor="admin", reason="v2 soon"
        )
        await db.commit()
    async with pctx.maker() as db:
        kinds = list(
            await db.scalars(
                select(AuditEvent.event_type)
                .where(AuditEvent.details["actor"].astext.in_(["t", "admin"]))
                .order_by(AuditEvent.id)
            )
        )
    assert kinds == ["plugin_lifecycle_deprecated"]  # the rolled-back moves left nothing


async def test_revoked_is_terminal_never_eligible_and_still_readable(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        row = await registry.transition(
            db, "test.math.sum", "1.0.0", Lifecycle.revoked, actor="admin", reason="bug"
        )
        await db.commit()
        assert registry.check_eligible(row, PermissionContext()) == ["lifecycle_revoked"]
        with pytest.raises(registry.IllegalLifecycleMove) as err:
            await registry.transition(
                db, "test.math.sum", "1.0.0", Lifecycle.active, actor="admin", reason="undo"
            )
        assert err.value.code == "revoked_terminal"
        await db.rollback()
        # The trigger refuses it too, even bypassing the service.
        with pytest.raises(DBAPIError, match="revoked"):
            await db.execute(
                update(PluginVersion)
                .where(PluginVersion.plugin_id == "test.math.sum")
                .values(lifecycle="active")
            )
        await db.rollback()
    async with pctx.maker() as db:
        again = await registry.get_version(db, "test.math.sum", "1.0.0")
    assert again is not None and again.lifecycle == "revoked" and again.input_schema


async def test_discovery_over_registered_rows(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        upper = await registry.get_version(db, "test.text.upper", "1.0.0")
        assert upper is not None
        matches = await discovery.discover(
            db,
            discovery.Query(accepts=upper.output_schema, permissions=frozenset({"agents:read"})),
        )
        again = await discovery.discover(
            db,
            discovery.Query(accepts=upper.output_schema, permissions=frozenset({"agents:read"})),
        )
    refs = [f"{m.candidate.plugin_id}@{m.candidate.version}" for m in matches]
    assert refs == [f"{m.candidate.plugin_id}@{m.candidate.version}" for m in again]
    # text consumers are found; the admin-scoped, gated and draft ones are not
    assert "test.text.count@1.0.0" in refs and "test.text.upper@1.1.0" in refs
    assert "test.scoped.read@1.0.0" not in refs
    assert "test.generated.summarise@0.1.0" not in refs
    assert "test.math.sum@1.0.0" not in refs
