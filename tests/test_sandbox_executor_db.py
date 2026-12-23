"""The executor's sandbox branch end to end: plugins.plugin_versions + plugins.artifacts in a
throwaway Postgres 17, the in-process DockerSandboxLauncher, real containers.

    TEST_DATABASE_URL=... SANDBOX_TEST_DOCKER=1 pytest -m "db and sandbox" \\
        tests/test_sandbox_executor_db.py

Tests that need no container (refusals before start) run with the database alone.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import uuid
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.approvals import ApprovalRequest
from app.models.auth import User
from app.models.plugins import Plugin, PluginArtifact, PluginExecution, PluginVersion
from app.plugins import catalogue, executor, registry
from app.plugins.contract import ErrorClass, ExecutionRequest, PermissionContext
from app.runtime.policy import Isolation
from app.sandbox.launcher import DockerSandboxLauncher, LauncherConfig
from app.sandbox.protocol import SandboxJob, SandboxResult
from tests import test_plugins_kit as kit

pytestmark = [pytest.mark.db, pytest.mark.sandbox]
DOCKER = os.environ.get("SANDBOX_TEST_DOCKER") == "1"
needs_docker = pytest.mark.skipif(not DOCKER, reason="SANDBOX_TEST_DOCKER=1 not set")
IMAGE = os.environ.get("SANDBOX_TEST_IMAGE", "aureon-sandbox:dev")

TEXT_IN = {
    "type": "object",
    "properties": {"text": {"type": "string", "maxLength": 10000}},
    "required": ["text"],
    "additionalProperties": False,
}
WORDS_OUT = {
    "type": "object",
    "properties": {"words": {"type": "integer"}, "top": {"type": "string"}},
    "required": ["words"],
    "additionalProperties": False,
}
ANY_OUT: dict[str, Any] = {"type": "object"}
NO_CONFIG = {"type": "object", "properties": {}, "additionalProperties": False}

WORD_COUNT = """
def run(inp, cfg):
    words = inp["text"].split()
    top = max(sorted(set(words)), key=words.count) if words else ""
    return {"words": len(words), "top": top}
"""
BAD_OUTPUT = "def run(inp, cfg):\n    return {'words': 'many'}\n"
SECRET_ECHO = """
def run(inp, cfg, secrets=None):
    import os
    return {"names": sorted(secrets or {}), "env_has": sorted(k for k in os.environ if "KEY" in k),
            "len": len((secrets or {}).get("API_KEY", ""))}
"""
HOSTILE = {
    "read": "def run(inp, cfg):\n    return {'x': open('/etc/shadow').read()}\n",
    "memory": (
        "def run(inp, cfg):\n    a = []\n    while True:\n        a.append(bytearray(8 << 20))\n"
    ),
    "spin": "def run(inp, cfg):\n    while True:\n        pass\n",
    "sleep": "import time\ndef run(inp, cfg):\n    time.sleep(600)\n",
    "net": "def run(inp, cfg):\n    import socket\n    socket.create_connection(('1.1.1.1', 53))\n",
}


def _zip(src: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("plugin.py", src)
    return buf.getvalue()


@dataclass
class SCtx:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    user_id: uuid.UUID
    runner: Any


@pytest.fixture
async def sctx(db_clean: str, settings: Settings) -> AsyncIterator[SCtx]:
    engine = create_async_engine(db_clean)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        user = User(email="sbx@test.local", password_hash="x", role_id=2)
        db.add(user)
        await db.flush()
        uid = user.id
    # Built-in in-process plugins from the shared kit (only in-process ones: the kit's
    # describe-only generated spec has no artifact).
    inproc = [kit.UPPER, kit.SLEEP]
    catalogue.install(catalogue.Catalogue(inproc))
    async with maker() as db:
        await registry.sync_catalogue(db, inproc, actor="test")
        await db.commit()
    tuned = settings.model_copy(
        update={"SANDBOX_ENABLED": True, "SANDBOX_IMAGE": IMAGE, "SANDBOX_MAX_MEMORY_MB": 512}
    )
    runner = None
    if DOCKER:
        runner = DockerSandboxLauncher(LauncherConfig(image=IMAGE, runtime="runsc",
                                                      max_concurrency=1))  # fmt: skip
    try:
        yield SCtx(maker, tuned, uid, runner)
    finally:
        catalogue.install(None)
        if runner is not None:
            await runner.aclose()
        await engine.dispose()


async def register(
    ctx: SCtx,
    plugin_id: str,
    src: str,
    *,
    version: str = "1.0.0",
    trust: str = "reviewed",
    output_schema: dict[str, Any] | None = None,
    secret_refs: tuple[str, ...] = (),
    timeout_s: int = 20,
    limits: dict[str, Any] | None = None,
    tamper: bool = False,
    lifecycle: str = "active",
    approval: bool = False,
) -> PluginVersion:
    """An imported plugin version + its artifact, as the import pipeline (D+E) would store it."""
    # plugins.artifacts is append-only (db_clean cannot empty it): a unique bundle per call
    src = f"# {plugin_id} {uuid.uuid4()}\n{src}"
    content = _zip(src)
    sha = hashlib.sha256(content).hexdigest()
    stored = _zip(src + "\n# tampered\n") if tamper else content
    async with ctx.maker() as db, db.begin():
        if await db.get(Plugin, plugin_id) is None:
            db.add(Plugin(id=plugin_id, name=plugin_id, description="imported test plugin",
                          category="analysis", capabilities=["test.sandbox"], author="tests",
                          creation_method="imported"))  # fmt: skip
        if await db.get(PluginArtifact, sha) is None:
            manifest = {"entrypoint": "plugin:run"}
            db.add(PluginArtifact(sha256=sha, content=stored, size_bytes=len(stored),
                                  manifest=manifest, created_by="tests"))  # fmt: skip
        # imported code runs only as a version an admin approved: an executed plugin.version
        # approval that granted the version's secrets (registry.granted_secrets)
        approval_req = ApprovalRequest(
            kind=registry.APPROVAL_KIND, target=f"{plugin_id}@{version}",
            summary="test approval", requested_by=ctx.user_id, status="executed",
            payload={"secret_refs": list(secret_refs)},
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )  # fmt: skip
        db.add(approval_req)
        await db.flush()
        row = PluginVersion(
            plugin_id=plugin_id, version=version, checksum=sha,
            input_schema=TEXT_IN, output_schema=output_schema or WORDS_OUT,
            config_schema=NO_CONFIG, determinism="deterministic", idempotent=True,
            retry_eligible=True, side_effect="none", execution_mode="sandbox",
            timeout_seconds=timeout_s,
            limits={"memory_mb": 128, "cpu_seconds": 5, "max_input_bytes": 100_000,
                    "max_output_bytes": 100_000, **(limits or {})},
            permissions=[], network="none", filesystem="none", secret_refs=list(secret_refs),
            approval_required=approval, trust=trust, creation_method="imported",
            source_ref="plugin:run", dependencies=[], ai_usage="none", lifecycle=lifecycle,
            artifact_sha256=sha, sandbox_image=IMAGE, policy={},
            approval_request_id=approval_req.id,
        )  # fmt: skip
        db.add(row)
    return row


def request(ctx: SCtx, ref: str, **kw: Any) -> ExecutionRequest:
    pid, ver = ref.split("@")
    return ExecutionRequest(
        correlation_id=uuid.uuid4(),
        plugin_id=pid,
        plugin_version=ver,
        inputs=kw.pop("inputs", {"text": "a b a"}),
        permission=PermissionContext(user_id=ctx.user_id, scopes=frozenset()),
        idempotency_key=f"k-{uuid.uuid4()}",
        **kw,
    )


async def row_of(ctx: SCtx, eid: uuid.UUID) -> PluginExecution:
    async with ctx.maker() as db:
        r = await db.get(PluginExecution, eid)
        assert r is not None
        return r


class CountingRunner:
    """Proves refusals happen before the runner is asked to start anything."""

    def __init__(self, iso: Isolation | None = Isolation.runc_hardened) -> None:
        self.iso = iso
        self.jobs: list[SandboxJob] = []

    async def available_isolation(self) -> Isolation | None:
        return self.iso

    async def run(
        self, job: SandboxJob, *, cancelled: asyncio.Event | None = None
    ) -> SandboxResult:
        self.jobs.append(job)
        return SandboxResult(status="succeeded", output={"words": 1}, isolation=self.iso,
                             sandbox_id="fake", cpu_ms=1, peak_memory_bytes=2,
                             resource_source="rusage")  # fmt: skip


# --- refusals (no container) ------------------------------------------------------------------


async def test_sandbox_disabled_or_unreachable_refuses_never_inproc(sctx: SCtx) -> None:
    await register(sctx, "test.imported.words", WORD_COUNT)
    off = sctx.settings.model_copy(update={"SANDBOX_ENABLED": False})
    r = await executor.execute(sctx.maker, request(sctx, "test.imported.words@1.0.0"),
                               settings=off, sandbox_runner=CountingRunner())  # fmt: skip
    assert (r.status, r.error_class, r.error_code) == (
        "refused", ErrorClass.isolation_unavailable, "isolation_unavailable")  # fmt: skip
    none = CountingRunner(iso=None)
    r = await executor.execute(sctx.maker, request(sctx, "test.imported.words@1.0.0"),
                               settings=sctx.settings, sandbox_runner=none)  # fmt: skip
    assert r.error_code == "isolation_unavailable" and not none.jobs
    row = await row_of(sctx, r.execution_id)
    assert row.status == "refused" and row.isolation is None and row.resource_source == "unknown"
    assert row.artifact_sha256 is not None and row.policy_digest is None


async def test_untrusted_needs_runsc_which_this_host_lacks(sctx: SCtx) -> None:
    await register(sctx, "test.untrusted.words", WORD_COUNT, trust="untrusted")
    runner = CountingRunner(iso=Isolation.runc_hardened)
    r = await executor.execute(sctx.maker, request(sctx, "test.untrusted.words@1.0.0"),
                               settings=sctx.settings, sandbox_runner=runner)  # fmt: skip
    assert (r.status, r.error_class, r.error_code) == (
        "refused", ErrorClass.isolation_unavailable, "isolation_insufficient")  # fmt: skip
    assert not runner.jobs


async def test_modified_artifact_is_an_integrity_error(sctx: SCtx) -> None:
    await register(sctx, "test.imported.tampered", WORD_COUNT, tamper=True)
    runner = CountingRunner()
    r = await executor.execute(sctx.maker, request(sctx, "test.imported.tampered@1.0.0"),
                               settings=sctx.settings, sandbox_runner=runner)  # fmt: skip
    assert (r.status, r.error_class, r.error_code) == (
        "refused", ErrorClass.integrity_error, "integrity_mismatch")  # fmt: skip
    assert not runner.jobs


async def test_lifecycle_approval_and_inputs_are_checked_first(sctx: SCtx) -> None:
    await register(sctx, "test.imported.draft", WORD_COUNT, lifecycle="draft")
    await register(sctx, "test.imported.gated", WORD_COUNT, approval=True)
    await register(sctx, "test.imported.ok", WORD_COUNT)
    runner = CountingRunner()
    for ref, code in (("test.imported.draft@1.0.0", "lifecycle_draft"),
                      ("test.imported.gated@1.0.0", "approval_required")):  # fmt: skip
        r = await executor.execute(sctx.maker, request(sctx, ref), settings=sctx.settings,
                                   sandbox_runner=runner)  # fmt: skip
        assert (r.status, r.error_code) == ("refused", code)
    bad = await executor.execute(
        sctx.maker, request(sctx, "test.imported.ok@1.0.0", inputs={"text": 5}),
        settings=sctx.settings, sandbox_runner=runner,
    )  # fmt: skip
    assert (bad.error_class, bad.error_message) == (ErrorClass.invalid_input, "1 problem(s): text")
    cfg = await executor.execute(
        sctx.maker, request(sctx, "test.imported.ok@1.0.0", config={"x": 1}),
        settings=sctx.settings, sandbox_runner=runner,
    )  # fmt: skip
    assert cfg.error_class is ErrorClass.invalid_config
    assert not runner.jobs


async def test_only_granted_secrets_reach_the_job(sctx: SCtx) -> None:
    await register(sctx, "test.imported.secret", SECRET_ECHO, output_schema=ANY_OUT,
                   secret_refs=("API_KEY",))  # fmt: skip
    runner = CountingRunner()
    missing = await executor.execute(sctx.maker, request(sctx, "test.imported.secret@1.0.0"),
                                     settings=sctx.settings, sandbox_runner=runner)  # fmt: skip
    assert (missing.status, missing.error_code) == ("refused", "secret_unavailable")

    async def broker(names: frozenset[str], row: Any, perm: Any) -> dict[str, SecretStr]:
        return {"API_KEY": SecretStr("k-123"), "OTHER_SECRET": SecretStr("never")}

    ok = await executor.execute(sctx.maker, request(sctx, "test.imported.secret@1.0.0"),
                                settings=sctx.settings, sandbox_runner=runner,
                                secret_provider=broker)  # fmt: skip
    assert ok.status == "succeeded"
    assert set(runner.jobs[-1].secrets) == {"API_KEY"}
    row = await row_of(sctx, ok.execution_id)
    assert "k-123" not in str(row.input_preview) + str(row.config) + str(row.resource)


# --- in-process accounting (Phase 2 path, Phase 3 columns) ------------------------------------


async def test_inproc_records_accounting_and_honours_cancellation(sctx: SCtx) -> None:
    queued = datetime.now(UTC) - timedelta(seconds=2)
    r = await executor.execute(
        sctx.maker,
        request(sctx, "test.text.upper@1.0.0", inputs={"text": "hi"}, worker_id="w1", fence=7,
                queued_at=queued),
        settings=sctx.settings,
    )  # fmt: skip
    assert r.status == "succeeded"
    row = await row_of(sctx, r.execution_id)
    assert (row.isolation, row.worker_id, row.fence) == ("inproc", "w1", 7)
    assert row.queue_ms is not None and row.queue_ms >= 1900
    assert row.resource_source == "rusage" and row.cpu_ms is not None
    assert row.peak_memory_bytes is None  # the process RSS is not the plugin's: unknown
    assert row.policy_digest and len(row.policy_digest) == 64 and row.policy_violations == []
    ev = asyncio.Event()
    task = asyncio.create_task(executor.execute(
        sctx.maker, request(sctx, "test.slow.sleep@1.0.0", inputs={"seconds": 3}),
        settings=sctx.settings, hooks=executor.Hooks(cancelled=ev),
    ))  # fmt: skip
    await asyncio.sleep(0.3)
    ev.set()
    c = await asyncio.wait_for(task, 5)
    assert (c.status, c.error_class) == ("cancelled", ErrorClass.cancelled)
    crow = await row_of(sctx, c.execution_id)
    assert crow.status == "cancelled" and crow.resource_source == "unknown" and crow.cpu_ms is None


# --- real containers --------------------------------------------------------------------------


@needs_docker
async def test_imported_reviewed_plugin_runs_in_the_sandbox(sctx: SCtx) -> None:
    await register(sctx, "test.imported.words", WORD_COUNT)
    r = await executor.execute(
        sctx.maker, request(sctx, "test.imported.words@1.0.0", inputs={"text": "a b a c"},
                            worker_id="w2", fence=3),
        settings=sctx.settings, sandbox_runner=sctx.runner,
    )  # fmt: skip
    assert r.status == "succeeded", r
    assert r.output == {"words": 4, "top": "a"} and r.python_only and r.output_digest
    row = await row_of(sctx, r.execution_id)
    assert row.isolation == "runc_hardened" and row.sandbox_id and len(row.sandbox_id) == 12
    assert row.resource_source == "rusage" and row.cpu_ms is not None
    assert row.peak_memory_bytes is not None and row.peak_memory_bytes > 1 << 20
    assert row.policy_digest and row.artifact_sha256 and row.ai_calls == 0
    assert row.resource["isolation"] == "runc_hardened" and "timings" in row.resource
    measured = {"duration_ms": row.duration_ms, "cpu_ms": row.cpu_ms,
                "peak_memory_bytes": row.peak_memory_bytes, **row.resource["timings"]}  # fmt: skip
    print("SANDBOX_EXEC", measured)
    # Same idempotency key: replayed, never run twice.
    again = await executor.execute(
        sctx.maker,
        request(sctx, "test.imported.words@1.0.0").model_copy(
            update={"idempotency_key": row.idempotency_key}
        ),
        settings=sctx.settings, sandbox_runner=sctx.runner,
    )  # fmt: skip
    assert again.replayed and again.execution_id == r.execution_id


@needs_docker
async def test_output_contract_is_enforced(sctx: SCtx) -> None:
    await register(sctx, "test.imported.badout", BAD_OUTPUT)
    r = await executor.execute(sctx.maker, request(sctx, "test.imported.badout@1.0.0"),
                               settings=sctx.settings, sandbox_runner=sctx.runner)  # fmt: skip
    assert (r.status, r.error_class, r.error_code) == (
        "failed", ErrorClass.invalid_output, "output_contract_violation")  # fmt: skip


@needs_docker
async def test_hostile_untrusted_plugins_under_hardened_runc(sctx: SCtx) -> None:
    """Explicit test-only override: untrusted at runc_hardened (production default: runsc)."""
    settings = sctx.settings.model_copy(update={"SANDBOX_MIN_ISOLATION_UNTRUSTED": "runc_hardened"})
    expect = {
        "read": ("failed", ErrorClass.policy_violation, "policy_violation"),
        "memory": ("failed", ErrorClass.resource_exhausted, "memory_limit"),
        "spin": ("timed_out", ErrorClass.timeout, "cpu_limit"),
        "sleep": ("timed_out", ErrorClass.timeout, "wall_timeout"),
        "net": ("failed", ErrorClass.policy_violation, "policy_violation"),
    }
    for name, src in HOSTILE.items():
        pid = f"test.untrusted.{name}"
        await register(sctx, pid, src, trust="untrusted", output_schema=ANY_OUT,
                       timeout_s=4, limits={"cpu_seconds": 2})  # fmt: skip
        r = await executor.execute(sctx.maker, request(sctx, f"{pid}@1.0.0"),
                                   settings=settings, sandbox_runner=sctx.runner)  # fmt: skip
        assert (r.status, r.error_class, r.error_code) == expect[name], (name, r)
        row = await row_of(sctx, r.execution_id)
        assert row.isolation == "runc_hardened" and row.sandbox_id, name
        if name in ("read", "net"):
            assert row.policy_violations, name
        if name == "spin":
            assert row.cpu_ms is not None and row.cpu_ms >= 1900
        assert not r.retry_eligible or r.error_class is ErrorClass.timeout


@needs_docker
async def test_cancellation_kills_the_sandbox(sctx: SCtx) -> None:
    await register(sctx, "test.imported.sleep", HOSTILE["sleep"], output_schema=ANY_OUT,
                   timeout_s=60)  # fmt: skip
    ev = asyncio.Event()
    task = asyncio.create_task(executor.execute(
        sctx.maker, request(sctx, "test.imported.sleep@1.0.0"), settings=sctx.settings,
        sandbox_runner=sctx.runner, hooks=executor.Hooks(cancelled=ev),
    ))  # fmt: skip
    await asyncio.sleep(1.5)
    ev.set()
    r = await asyncio.wait_for(task, 20)
    assert (r.status, r.error_class) == ("cancelled", ErrorClass.cancelled)
    row = await row_of(sctx, r.execution_id)
    assert row.status == "cancelled" and row.sandbox_id and row.resource_source == "unknown"
