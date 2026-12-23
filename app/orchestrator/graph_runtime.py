"""Durable step services for one graph step attempt (checkpoints, the side-effect ledger),
exposed to in-process plugins through `PluginContext` (app/plugins/contract.py
`checkpoint`, `last_checkpoint`, `side_effect_once`, `record_side_effect`).

Handlers are synchronous and run in a worker thread (`asyncio.to_thread`); the services run
their database work on the worker's event loop (`run_coroutine_threadsafe`) and block the
handler thread until it is durable. Every write is fenced by the attempt's claim: once the
lease is lost, a checkpoint or ledger commit is refused and the handler gets a PluginError
(`lease_lost`), so a stale attempt cannot overwrite the state of the attempt that replaced it.

The services also collect python-only violations of the attempt (a listener on
app/ai/python_only.py), so the engine fails the step finally with `python_only_model_call`
whatever the executor classified the exception as.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import Callable, Coroutine, Iterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import python_only
from app.orchestrator import graph_store
from app.orchestrator import side_effects as ledger
from app.orchestrator.graph_store import GraphClaim
from app.orchestrator.task_store import record_event
from app.plugins.contract import STEP_SERVICES, PluginError

CALL_TIMEOUT_SECONDS = 30.0


class StepServices:
    def __init__(
        self,
        claim: GraphClaim,
        sm: async_sessionmaker[AsyncSession],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.claim = claim
        self.sm = sm
        self.loop = loop
        self.last_checkpoint: dict[str, Any] | None = claim.checkpoint
        self.violations: list[str] = []
        self.lease_lost = False

    # --- plumbing -------------------------------------------------------------------------

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            coro.close()
            raise PluginError("step_services_blocking", "step services are for sync handlers")
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(CALL_TIMEOUT_SECONDS)

    def _key(self, name: str) -> str:
        return ledger.step_key(self.claim.task_id, self.claim.step_key, f"fx:{name}")

    async def _event(self, db: AsyncSession, event: str, detail: dict[str, Any]) -> None:
        c = self.claim
        await record_event(
            db,
            c.task_id,
            f"worker:{c.worker_id}",
            event,
            step_id=c.step_id,
            detail={"step": c.step_key, "fence": c.fence, **detail},
            correlation_id=c.correlation_id,
            plugin_id=c.plugin_id,
            plugin_version=c.plugin_version,
        )

    # --- checkpoints ----------------------------------------------------------------------

    def checkpoint(self, state: dict[str, Any]) -> int:
        if not isinstance(state, dict):
            raise PluginError("invalid_checkpoint", "a checkpoint is a JSON object")

        async def go() -> int | None:
            async with self.sm() as db:
                try:
                    seq = await graph_store.save_checkpoint(db, self.claim, state)
                except ValueError:
                    raise PluginError("checkpoint_too_large", "checkpoint over 64 KiB") from None
                await db.commit()
                return seq

        seq = self._run(go())
        if seq is None:
            self.lease_lost = True
            raise PluginError("lease_lost", "this attempt no longer holds the step lease")
        self.last_checkpoint = dict(state)
        return int(seq)

    # --- side effects ---------------------------------------------------------------------

    def side_effect_once(
        self,
        name: str,
        *,
        kind: str,
        target: str,
        perform: Callable[[], dict[str, Any]],
        atomic: bool,
    ) -> dict[str, Any]:
        key = self._key(name)
        key_sha = hashlib.sha256(key.encode()).hexdigest()[:16]
        c = self.claim

        async def begin() -> ledger.Begin:
            async with self.sm() as db:
                try:
                    b = await ledger.begin(
                        db,
                        key,
                        kind=kind,
                        target=target,
                        fence=c.fence,
                        task_id=c.task_id,
                        step_id=c.step_id,
                        plugin_id=c.plugin_id,
                        plugin_version=c.plugin_version,
                        takeover=atomic,
                    )
                except ledger.LedgerError as exc:
                    raise PluginError(exc.code, str(exc)) from None
                if b.decision == "reuse":
                    await self._event(
                        db,
                        "side_effect_recorded",
                        {"key_sha": key_sha, "kind": kind, "status": "reused"},
                    )
                await db.commit()
                return b

        b = self._run(begin())
        if b.decision == "reuse":
            return dict(b.result)
        if b.decision == "blocked":
            raise PluginError("side_effect_uncertain", "a side effect's outcome is unknown")
        try:
            result = perform()
        except Exception:

            async def fail() -> None:
                async with self.sm() as db:
                    if atomic:
                        await ledger.abort(db, key, fence=c.fence)
                    else:
                        await ledger.mark_uncertain(db, key, fence=c.fence)
                    await db.commit()

            self._run(fail())
            if atomic:
                raise
            raise PluginError("side_effect_uncertain", "a side effect failed midway") from None
        if not isinstance(result, dict):
            result = {"value": result}

        async def commit() -> bool:
            async with self.sm() as db:
                ok = await ledger.commit(db, key, fence=c.fence, result=result)
                if ok:
                    await self._event(
                        db,
                        "side_effect_recorded",
                        {"key_sha": key_sha, "kind": kind, "status": "committed"},
                    )
                await db.commit()
                return ok

        if not self._run(commit()):
            self.lease_lost = True
            raise PluginError("lease_lost", "this attempt no longer holds the step lease")
        return result

    def record(self, kind: str, name: str, target: str) -> None:
        """record_side_effect(kind, key=...) inside a graph step: a committed ledger entry."""
        self.side_effect_once(name, kind=kind, target=target, perform=lambda: {}, atomic=True)


_LISTENING = False


def _on_violation(scope: python_only.PythonOnlyScope, entrypoint: str) -> None:
    svc = STEP_SERVICES.get()
    if isinstance(svc, StepServices):
        svc.violations.append(entrypoint[:64])


@contextlib.contextmanager
def bind(services: StepServices) -> Iterator[StepServices]:
    global _LISTENING
    if not _LISTENING:
        python_only.on_violation(_on_violation)
        _LISTENING = True
    token = STEP_SERVICES.set(services)
    try:
        yield services
    finally:
        STEP_SERVICES.reset(token)


__all__ = ["StepServices", "bind"]
