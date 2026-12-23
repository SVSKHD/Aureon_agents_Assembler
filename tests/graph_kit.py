"""Test plugins and DB helpers for the graph engine tests (tests/test_graph_*,
tests/test_recovery_*). Not a test module.

The plugins are tiny and deterministic except where timing is the point (`sleep_echo` reports
its own start/end wall times so tests can prove overlap). `ckpt_effect` is the Demo D step: it
checkpoints, performs one side effect through the ledger (appending a line to a file) and then
works for a while, resuming from its checkpoint on a later attempt.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.auth import User
from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.plugins import catalogue
from app.plugins.contract import (
    Category,
    Determinism,
    NoConfig,
    PluginContext,
    PluginError,
    PluginSpec,
    Provenance,
    ResourceLimits,
    Strict,
)
from tests import test_plugins_kit as kit

# --- models -----------------------------------------------------------------------------------


class SleepEchoIn(Strict):
    seconds: float = 0.0
    value: int = 0


class SleepEchoOut(Strict):
    value: int
    started: float
    ended: float
    pid: int


class NIn(Strict):
    n: int


class ItemsOut(Strict):
    items: list[int]
    count: int


class AddIn(Strict):
    x: int
    y: int = 0


class ValueOut(Strict):
    value: int


class ValuesIn(Strict):
    values: list[int]


class FlakyIn(Strict):
    key: str
    fail_times: int = 1


class TextOut(Strict):
    text: str


class CkptIn(Strict):
    effect_file: str
    work_seconds: float = 0.0
    label: str = "demo"


class CkptOut(Strict):
    phases: list[str]
    effect: dict[str, Any]
    resumed_from: int | None
    pid: int


class EffectIn(Strict):
    effect_file: str
    label: str = "x"


class EffectOut(Strict):
    effect: dict[str, Any]


# --- handlers ---------------------------------------------------------------------------------


def sleep_echo(ctx: PluginContext, inp: SleepEchoIn, cfg: NoConfig) -> SleepEchoOut:
    t0 = time.time()
    if inp.seconds:
        time.sleep(inp.seconds)
    return SleepEchoOut(value=inp.value, started=t0, ended=time.time(), pid=os.getpid())


def make_items(ctx: PluginContext, inp: NIn, cfg: NoConfig) -> ItemsOut:
    items = list(range(1, inp.n + 1))
    return ItemsOut(items=items, count=len(items))


def add(ctx: PluginContext, inp: AddIn, cfg: NoConfig) -> ValueOut:
    return ValueOut(value=inp.x + inp.y)


def total(ctx: PluginContext, inp: ValuesIn, cfg: NoConfig) -> ValueOut:
    return ValueOut(value=sum(inp.values))


FLAKY: dict[str, int] = {}


def flaky(ctx: PluginContext, inp: FlakyIn, cfg: NoConfig) -> ValueOut:
    n = FLAKY.get(inp.key, 0) + 1
    FLAKY[inp.key] = n
    if n <= inp.fail_times:
        raise ConnectionError("transient")  # internal_error: retry-eligible
    return ValueOut(value=n)


def always_fail(ctx: PluginContext, inp: AddIn, cfg: NoConfig) -> ValueOut:
    raise PluginError("always_fails", "this step always fails")


def model_call(ctx: PluginContext, inp: AddIn, cfg: NoConfig) -> ValueOut:
    """Simulates a plugin that reaches a model-call entry point (the same guard the gateway,
    the providers and the Claude CLI call first)."""
    from app.ai.python_only import check_model_call_allowed

    check_model_call_allowed("ClaudeGateway.call")
    return ValueOut(value=inp.x)


def text_out(ctx: PluginContext, inp: AddIn, cfg: NoConfig) -> TextOut:
    return TextOut(text=str(inp.x))


def _append(path: str, line: str) -> dict[str, Any]:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return {"line": line, "pid": os.getpid()}


def ckpt_effect(ctx: PluginContext, inp: CkptIn, cfg: NoConfig) -> CkptOut:
    """Phase 1 (prepare) -> checkpoint -> the side effect (once, ledger) -> checkpoint ->
    phase 2 (long work, killable) -> done. A later attempt resumes after the last checkpoint."""
    state = dict(ctx.last_checkpoint or {})
    resumed = state.get("seq")
    phases: list[str] = list(state.get("phases", []))
    if "prepared" not in phases:
        phases.append("prepared")
        ctx.checkpoint({"phases": phases, "seq": 1})
    effect = ctx.side_effect_once(
        "notify",
        kind="internal_write",
        target=f"file:{Path(inp.effect_file).name}",
        perform=lambda: _append(inp.effect_file, f"{inp.label} pid={os.getpid()}"),
    )
    if "effect_done" not in phases:
        phases.append("effect_done")
        ctx.checkpoint({"phases": phases, "seq": 2})
    if "worked" not in phases:
        deadline = time.time() + inp.work_seconds
        while time.time() < deadline:  # killable work
            time.sleep(0.05)
        phases.append("worked")
        ctx.checkpoint({"phases": phases, "seq": 3})
    return CkptOut(phases=phases, effect=effect, resumed_from=resumed, pid=os.getpid())


def effect_then_crash(ctx: PluginContext, inp: EffectIn, cfg: NoConfig) -> EffectOut:
    """Non-atomic side effect whose process dies before the commit (simulated: raises after
    acting, inside perform)."""

    def act() -> dict[str, Any]:
        _append(inp.effect_file, inp.label)
        raise RuntimeError("died after acting")

    return EffectOut(effect=ctx.side_effect_once("crash", kind="external_write", perform=act))


def effect_once(ctx: PluginContext, inp: EffectIn, cfg: NoConfig) -> EffectOut:
    return EffectOut(
        effect=ctx.side_effect_once(
            "once", kind="internal_write", perform=lambda: _append(inp.effect_file, inp.label)
        )
    )


# --- specs ------------------------------------------------------------------------------------


def _spec(pid: str, handler: Any, inp: type, out: type, **kw: Any) -> PluginSpec:
    return PluginSpec(
        plugin_id=pid,
        name=pid.replace(".", " ").title(),
        description=f"graph test plugin {pid}",
        version="1.0.0",
        category=Category.control,
        capabilities=frozenset({"test.graph"}),
        input_model=inp,
        output_model=out,
        handler=handler,
        provenance=Provenance(source_ref=f"tests.graph_kit:{handler.__name__}"),
        **kw,
    )


ND = {"determinism": Determinism.nondeterministic}
SLEEP_ECHO = _spec(
    "test.graph.sleep_echo",
    sleep_echo,
    SleepEchoIn,
    SleepEchoOut,
    limits=ResourceLimits(timeout_seconds=120),
    **ND,
)
ITEMS = _spec("test.graph.items", make_items, NIn, ItemsOut)
ADD = _spec("test.graph.add", add, AddIn, ValueOut)
TOTAL = _spec("test.graph.total", total, ValuesIn, ValueOut)
FLAKY_SPEC = _spec("test.graph.flaky", flaky, FlakyIn, ValueOut, **ND)
FAIL = _spec("test.graph.fail", always_fail, AddIn, ValueOut)
MODEL = _spec("test.graph.model_call", model_call, AddIn, ValueOut)
TEXT = _spec("test.graph.text", text_out, AddIn, TextOut)
# Non-idempotent (not retry-eligible): a timeout or lost worker is `outcome_unknown`.
NONIDEM_SLEEP = _spec(
    "test.graph.nonidem_sleep",
    sleep_echo,
    SleepEchoIn,
    SleepEchoOut,
    idempotent=False,
    retry_eligible=False,
    limits=ResourceLimits(timeout_seconds=120),
    **ND,
)
CKPT = _spec(
    "test.graph.ckpt_effect",
    ckpt_effect,
    CkptIn,
    CkptOut,
    idempotent=True,
    limits=ResourceLimits(timeout_seconds=300),
    **ND,
)
CRASH_EFFECT = _spec("test.graph.effect_crash", effect_then_crash, EffectIn, EffectOut, **ND)
EFFECT_ONCE = _spec("test.graph.effect_once", effect_once, EffectIn, EffectOut, **ND)

GRAPH_SPECS = [
    SLEEP_ECHO,
    ITEMS,
    ADD,
    TOTAL,
    FLAKY_SPEC,
    FAIL,
    MODEL,
    TEXT,
    NONIDEM_SLEEP,
    CKPT,
    CRASH_EFFECT,
    EFFECT_ONCE,
]
# The Phase 2 kit minus its sandbox draft (ck_plugin_versions_sandbox_artifact, migration
# 0045, refuses an imported/generated sandbox version without an artifact).
KIT_SPECS = [s for s in kit.ALL if s is not kit.DRAFT]
ALL_SPECS = KIT_SPECS + GRAPH_SPECS


def step(key: str, plugin: str, **kw: Any) -> dict[str, Any]:
    return {"key": key, "plugin": plugin if "@" in plugin else f"{plugin}@1.0.0", **kw}


def definition(wid: str, steps: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    return {"schema_version": 2, "id": wid, "title": wid, "steps": steps, **kw}


# --- DB context -------------------------------------------------------------------------------


@dataclass
class GCtx:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    admin_id: uuid.UUID
    user_id: uuid.UUID
    other_id: uuid.UUID
    url: str


def tuned(settings: Settings, **over: Any) -> Settings:
    base: dict[str, Any] = {
        "ORCH_TASK_LEASE_SECONDS": 120,
        "ORCH_TASK_WORKER_CONCURRENCY": 8,
        "ORCH_TASK_MAX_RUNNING_PER_USER": 4,
        "ORCH_TASK_MAX_STEPS": 10,
        "ORCH_GRAPH_MAX_PARALLEL": 4,
        "ORCH_STEP_LEASE_SECONDS": 30,
        "ORCH_STEP_HEARTBEAT_SECONDS": 2,
    }
    base.update(over)
    return settings.model_copy(update=base)


@pytest.fixture
async def gctx(db_clean: str, settings: Settings) -> AsyncIterator[GCtx]:
    from app.auth.security import hash_password
    from app.plugins import registry

    engine = create_async_engine(db_clean, pool_size=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        users = [
            User(email=f"{n}@test.local", password_hash=hash_password(kit.PASSWORD), role_id=r)
            for n, r in (("admin", 1), ("user", 2), ("other", 2))
        ]
        db.add_all(users)
        await db.flush()
        ids = [u.id for u in users]
    catalogue.install(catalogue.Catalogue(ALL_SPECS))
    async with maker() as db:
        await registry.sync_catalogue(db, ALL_SPECS, actor="test")
        await db.commit()
    FLAKY.clear()
    kit.FLAKY_CALLS.clear()
    try:
        yield GCtx(maker, tuned(settings), ids[0], ids[1], ids[2], db_clean)
    finally:
        catalogue.install(None)
        await engine.dispose()


async def publish(ctx: GCtx, defn: dict[str, Any]) -> Any:
    from app.plugins import workflows

    async with ctx.maker() as db:
        row, _ = await workflows.create_version(
            db, workflows.parse_definition(defn), actor="admin", settings=ctx.settings
        )
        await db.commit()
        return row


async def start(
    ctx: GCtx,
    wid: str,
    version: int = 1,
    *,
    key: str | None = None,
    inputs: dict[str, Any] | None = None,
    owner: uuid.UUID | None = None,
) -> OrchTask:
    from app.orchestrator.scopes import scopes_for_role
    from app.plugins import workflows

    async with ctx.maker() as db:
        started = await workflows.start_run(
            db,
            wid,
            version,
            owner_user_id=owner or ctx.user_id,
            scopes=scopes_for_role("user"),
            settings=ctx.settings,
            idempotency_key=key or f"run-{uuid.uuid4().hex[:12]}",
            inputs=inputs,
        )
        await db.commit()
        return started.task


async def drain(
    ctx: GCtx,
    task_id: uuid.UUID,
    *,
    max_passes: int = 80,
    settings: Settings | None = None,
    worker_id: str = "w1",
    until: tuple[str, ...] = ("succeeded", "failed", "cancelled"),
) -> OrchTask:
    """Run worker passes (the real `run_once`) until the run reaches one of `until`."""
    import asyncio

    from app.workers.orchestrator import run_once

    for _ in range(max_passes):
        ran = await run_once(
            ctx.maker, settings or ctx.settings, worker_id=worker_id, freefall=None
        )
        async with ctx.maker() as db:
            task = await db.get(OrchTask, task_id, populate_existing=True)
            assert task is not None
            if task.status in until:
                return task
        if not ran:
            await asyncio.sleep(0.25)  # retries fall due on the wall clock
    raise AssertionError("graph run did not finish")


async def steps_by_key(ctx: GCtx, task_id: uuid.UUID) -> dict[str, OrchStep]:
    async with ctx.maker() as db:
        rows = await db.scalars(
            select(OrchStep).where(OrchStep.task_id == task_id).order_by(OrchStep.ordinal)
        )
        return {s.step_key or str(s.ordinal): s for s in rows}


async def events(ctx: GCtx, task_id: uuid.UUID, name: str | None = None) -> list[OrchEvent]:
    async with ctx.maker() as db:
        stmt = select(OrchEvent).where(OrchEvent.task_id == task_id).order_by(OrchEvent.id)
        if name:
            stmt = stmt.where(OrchEvent.event == name)
        return list(await db.scalars(stmt))


async def exec_output(ctx: GCtx, step: OrchStep) -> dict[str, Any]:
    from app.models.plugins import PluginExecution

    async with ctx.maker() as db:
        row = await db.get(PluginExecution, uuid.UUID(step.output["execution_id"]))
        assert row is not None and row.output is not None
        return dict(row.output)


__all__ = ["ALL_SPECS", "GCtx", "drain", "gctx", "publish", "replace", "start", "step"]
