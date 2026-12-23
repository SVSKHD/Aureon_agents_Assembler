"""Phase 3 security review (workstream T): unit-level findings and soundness checks.

See docs/platform/phase3-notes/security-review.md. A test marked
`xfail(strict=True, reason="SR-xx ...")` demonstrates an unfixed finding: it fails today and
will XPASS (and so fail the suite) once the finding is fixed, so the marker must be removed
together with the fix.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import uuid
from pathlib import Path

import pytest

from app.ai.python_only import (
    PythonOnlyViolation,
    check_model_call_allowed,
    python_only_scope,
)
from app.orchestrator import side_effects as ledger
from app.workflows import compiler as wfc
from app.workflows import conditions

ROOT = Path(__file__).resolve().parents[1]


def _run_isolated(code: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run `code` in a fresh interpreter (the repo on sys.path). A pathological case is killed
    at `timeout` instead of hanging the suite (subprocess.run kills the child)."""
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )


# --- SR-01: imported JSON Schemas are evaluated in-process with a backtracking regex engine -----


def test_sr01_sandbox_output_schema_pattern_cannot_stall_the_worker() -> None:
    # The plugin author controls both the output schema (manifest) and the output (the
    # sandboxed code). _apply_sandbox_result validates the output in the worker process.
    _run_isolated(
        """
        from app.plugins.executor import _schema_errors
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}}}
        _schema_errors(schema, {"s": "a" * 34 + "!"})
        """,
        timeout=10,
    )


# --- SR-02: the workflow compiler expands imported schemas without bounds ---------------------


def test_sr02_compiler_schema_expansion_is_bounded() -> None:
    _run_isolated(
        """
        from app.workflows.compiler import schema_types
        n = 26
        defs = {f"a{i}": {"anyOf": [{"$ref": f"#/$defs/a{i+1}"}, {"$ref": f"#/$defs/a{i+1}"}]}
                for i in range(n)}
        defs[f"a{n}"] = {"type": "string"}
        schema_types({"$ref": "#/$defs/a0"}, {"$defs": defs})
        """,
        timeout=10,
    )


def _info(pid: str, out_schema: dict, in_schema: dict | None = None) -> wfc.PluginInfo:
    return wfc.PluginInfo(
        plugin_id=pid,
        version="1.0.0",
        checksum="c" * 64,
        lifecycle="active",
        approval_required=False,
        execution_mode="sandbox",
        ai_usage="none",
        idempotent=True,
        side_effect="none",
        timeout_seconds=30,
        input_schema=in_schema or {"type": "object", "properties": {}},
        output_schema=out_schema,
    )


def test_sr02_compiler_self_referencing_schema_is_a_compile_error() -> None:
    loop = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"v": {"$ref": "#/$defs/a"}},
        "$defs": {"a": {"anyOf": [{"$ref": "#/$defs/a"}]}},
    }
    plugins = {
        "imp.up@1.0.0": _info("imp.up", loop),
        "imp.down@1.0.0": _info(
            "imp.down", {"type": "object"}, {"type": "object", "properties": {"x": {}}}
        ),
    }
    defn = {
        "schema_version": 2,
        "id": "sr.loop",
        "title": "loop",
        "steps": [
            {"key": "up", "plugin": "imp.up@1.0.0"},
            {
                "key": "down",
                "plugin": "imp.down@1.0.0",
                "depends_on": ["up"],
                "input_refs": {"x": "step:up.v"},
            },
        ],
    }
    with pytest.raises(wfc.CompileError) as e:
        wfc.compile_workflow(defn, plugins)
    assert e.value.code == "schema_too_complex"


# --- SR-08: python-only scope follows plain threads (fixed) -----------------------------------


def test_sr08_python_only_scope_follows_threads() -> None:
    refused: list[BaseException] = []

    def model_call() -> None:
        try:
            check_model_call_allowed("claude_gateway.call")
        except PythonOnlyViolation as exc:
            refused.append(exc)

    with python_only_scope(run_id="r", step_id="s", plugin_ref="p@1.0.0"):
        t = threading.Thread(target=model_call)
        t.start()
        t.join()
    assert refused, "a model call from a worker thread inside a python-only step was allowed"


def _refused(fn_name: str = "claude_gateway.call") -> bool:
    try:
        check_model_call_allowed(fn_name)
    except PythonOnlyViolation:
        return True
    return False


def test_sr08_raw_start_new_thread_and_pools() -> None:
    import _thread
    from concurrent.futures import ThreadPoolExecutor

    done = threading.Event()
    seen: list[bool] = []

    def raw() -> None:
        seen.append(_refused())
        done.set()

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with python_only_scope(run_id="r", step_id="s", plugin_ref="p@1.0.0"):
            _thread.start_new_thread(raw, ())
            assert done.wait(5)
            # The pool's only worker is created inside the scope ...
            assert pool.submit(_refused).result(5) is True
            # ... and a thread started inside the scope keeps it after the scope ends.
            t_seen: list[bool] = []
            gate = threading.Event()
            t = threading.Thread(target=lambda: (gate.wait(5), t_seen.append(_refused())))
            t.start()
        gate.set()
        t.join(5)
        # Outside the scope the same worker answers for the submitter's context: allowed.
        assert pool.submit(_refused).result(5) is False
    finally:
        pool.shutdown(wait=True)
    assert seen == [True]
    assert t_seen == [True]
    assert _refused() is False


def test_sr08_threads_outside_scope_unaffected() -> None:
    seen: list[bool] = []
    t = threading.Thread(target=lambda: seen.append(_refused()))
    t.start()
    t.join(5)
    assert seen == [False]


def test_python_only_scope_covers_to_thread_and_tasks() -> None:
    """Sound: asyncio.to_thread and tasks copy the context, so the scope follows them."""
    import asyncio

    async def go() -> list[str]:
        seen: list[str] = []

        def sync_call() -> None:
            try:
                check_model_call_allowed("x")
            except PythonOnlyViolation:
                seen.append("thread")

        async def async_call() -> None:
            try:
                check_model_call_allowed("y")
            except PythonOnlyViolation:
                seen.append("task")

        with python_only_scope(run_id="r"):
            await asyncio.to_thread(sync_call)
            await asyncio.create_task(async_call())
        check_model_call_allowed("outside")  # no scope: allowed
        return seen

    assert asyncio.run(go()) == ["thread", "task"]


# --- SR-11: ledger keys are truncated, so long side-effect names collide ---------------------


def test_sr11_ledger_keys_never_collide() -> None:
    task_id = uuid.uuid4()
    key = "k" * 64
    a = ledger.step_key(task_id, key, "fx:" + "n" * 120 + "_first")
    b = ledger.step_key(task_id, key, "fx:" + "n" * 120 + "_second")
    assert a != b


# --- sound: the condition language -----------------------------------------------------------


def test_conditions_never_execute_code_and_bounds_hold() -> None:
    def resolver(key: str, path: str | None) -> object:
        return conditions.MISSING

    # code-looking strings are inert literals
    for payload in ("__import__('os').system('id')", "{{7*7}}", "${jndi:x}"):
        v = conditions.evaluate({"op": "eq", "args": [payload, payload]}, resolver)
        assert v.run is True
    # unknown ops / extra keys / attribute-style nodes are refused, never interpreted
    for bad in (
        {"op": "__class__", "args": [1]},
        {"op": "eq", "args": [1, 1], "x": 1},
        {"call": "len"},
        {"op": "eq", "args": [{"ref": "step:a.__class__.__mro__"}, 1]},
    ):
        assert conditions.evaluate(bad, resolver).reason == "condition_error"
    # depth and size limits are enforced at evaluation too (not only at compile)
    deep: object = True
    for _ in range(conditions.MAX_DEPTH + 1):
        deep = {"op": "not", "args": [deep]}
    assert conditions.evaluate(deep, resolver).reason == "condition_error"
    wide = {"op": "and", "args": [{"op": "eq", "args": [1, 1]}] * 16}
    wide = {"op": "and", "args": [wide] * 16}
    assert conditions.evaluate(wide, resolver).reason == "condition_error"
    very_deep: object = 1
    for _ in range(5000):
        very_deep = {"op": "not", "args": [very_deep]}
    assert conditions.evaluate(very_deep, resolver).reason == "condition_error"


def test_compiler_rejects_cycles_forward_refs_and_unbounded_foreach() -> None:
    info = _info("imp.p", {"type": "object", "properties": {"items": {"type": "array"}}})
    plugins = {"imp.p@1.0.0": info}

    def codes(steps: list[dict]) -> list[str]:
        with pytest.raises(wfc.CompileError) as exc:
            wfc.compile_workflow(
                {"schema_version": 2, "id": "sr.c", "title": "t", "steps": steps}, plugins
            )
        return exc.value.codes

    p = "imp.p@1.0.0"
    assert "cycle" in codes(
        [
            {"key": "a", "plugin": p, "depends_on": ["b"]},
            {"key": "b", "plugin": p, "depends_on": ["a"]},
        ]
    )
    assert "forward_ref" in codes(
        [
            {"key": "a", "plugin": p, "input_refs": {"x": "step:b.items"}},
            {"key": "b", "plugin": p},
        ]
    )
    assert "unbounded_foreach" in codes(
        [
            {"key": "a", "plugin": p},
            {"key": "b", "plugin": p, "depends_on": ["a"], "foreach": {"items": "step:a.items"}},
        ]
    )
    assert "too_many_steps" in codes(
        [
            {"key": "a", "plugin": p},
            *[
                {
                    "key": f"f{i}",
                    "plugin": p,
                    "depends_on": ["a"],
                    "foreach": {"items": "step:a.items", "max_items": 32},
                }
                for i in range(2)
            ],
        ]
    )


# --- sound: the sandbox launcher service authentication and wire limits ----------------------


async def test_launcher_service_auth_and_body_cap() -> None:
    import httpx

    from app.sandbox.service import create_app
    from app.sandbox.wire import MAX_BODY_BYTES

    class Runner:
        calls = 0

        async def available_isolation(self):  # type: ignore[no-untyped-def]
            return None

        async def run(self, job, *, cancelled=None):  # type: ignore[no-untyped-def]
            Runner.calls += 1
            raise AssertionError("must not run")

    token = "t" * 40
    with pytest.raises(ValueError):
        create_app(Runner(), "short")
    app = create_app(Runner(), token)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://launcher"
    ) as c:
        assert (await c.get("/v1/health")).status_code == 401
        wrong = {"Authorization": "Bearer " + "t" * 39 + "u"}
        assert (await c.get("/v1/health", headers=wrong)).status_code == 401
        assert (await c.get("/v1/health", headers={"Authorization": token})).status_code == 401
        auth = {"Authorization": f"Bearer {token}"}
        big = {**auth, "Content-Length": str(MAX_BODY_BYTES + 1)}
        assert (await c.post("/v1/run", content=b"x", headers=big)).status_code in (413, 400)
        assert (await c.post("/v1/run", content=b"{not json", headers=auth)).status_code == 422
        extra = {"job_id": str(uuid.uuid4()), "bundle_b64": "", "container": {"Privileged": True}}
        assert (await c.post("/v1/run", json=extra, headers=auth)).status_code == 422
    assert Runner.calls == 0


def test_launcher_refuses_any_weakened_container_config() -> None:
    import json

    from app.runtime.policy import Isolation
    from app.sandbox import launcher as L
    from app.sandbox.protocol import SandboxJob, SandboxLimits

    seccomp = L.load_seccomp(L.DEFAULT_SECCOMP)
    job = SandboxJob(
        job_id=uuid.uuid4(),
        plugin_ref="p@1.0.0",
        artifact_sha256="0" * 64,
        bundle=b"",
        entrypoint="m:f",
        limits=SandboxLimits(
            timeout_seconds=5,
            cpu_seconds=5,
            cpus=1,
            memory_mb=64,
            pids=16,
            tmpfs_mb=8,
            max_output_bytes=4096,
        ),
        isolation_required=Isolation.runc_hardened,
        labels={"run_id": "x; rm -rf /", "step_id": "ok-1"},
    )
    cfg = L.build_container_config(
        job, image="img:1", runtime="runc", seccomp_json=seccomp, deadline_ts=1
    )
    L._assert_hardened(cfg, image="img:1", seccomp_json=seccomp)
    assert "aureon.run_id" not in cfg["Labels"]  # a label value outside the allowlist is dropped
    assert cfg["HostConfig"]["Binds"] == [] and cfg["Env"] == list(L.CONTAINER_ENV)
    mutations = [
        ("HostConfig", "NetworkMode", "bridge"),
        ("HostConfig", "Privileged", True),
        ("HostConfig", "CapAdd", ["SYS_ADMIN"]),
        ("HostConfig", "Binds", ["/:/host"]),
        ("HostConfig", "PidMode", "host"),
        ("HostConfig", "ReadonlyRootfs", False),
        ("HostConfig", "MemorySwap", -1),
        ("HostConfig", "SecurityOpt", ["seccomp=unconfined"]),
        ("HostConfig", "Devices", [{"PathOnHost": "/dev/kmsg"}]),
        (None, "User", "0:0"),
        (None, "Env", [*L.CONTAINER_ENV, "TOKEN=x"]),
        (None, "Image", "other:1"),
    ]
    for where, key, value in mutations:
        bad = json.loads(json.dumps(cfg))
        (bad["HostConfig"] if where else bad)[key] = value
        with pytest.raises(L.SandboxConfigError):
            L._assert_hardened(bad, image="img:1", seccomp_json=seccomp)


def test_supervisor_frame_parsing_is_bounded() -> None:
    import io

    from app.sandbox import supervisor as S

    for raw in (
        b"",
        b"AUREON-JOB 1 99999999999999\n",
        b"AUREON-JOB 1 " + b"9" * 40,
        b"AUREON-JOB 1 26000000\n",
        b"AUREON-JOB 2 2\n{}",
        b"AUREON-JOB 1 10\n{}",
        b"AUREON-JOB 1 2\n[]",
    ):
        with pytest.raises(S.JobError):
            S.read_job(io.BytesIO(raw))
    from app.sandbox.launcher import parse_supervisor_line

    assert parse_supervisor_line(b'{"protocol":1,"status":"succeeded"}\nnot json') is None
    assert parse_supervisor_line(b'["protocol",1]') is None
    assert parse_supervisor_line(b'{"protocol":2}') is None


def test_sr12_merged_catalogue_lock_matches_the_built_in_code() -> None:
    # Every built-in closure includes app.plugins.contract; a stale lock makes builtin_integrity
    # False for every built-in, so resolve_policy refuses all of them (integrity_mismatch).
    import os

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    r = subprocess.run(
        [sys.executable, "-m", "app.plugins.closure", "--check"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stdout[-500:]


def test_sr01_bounded_schema_keywords_keep_their_meaning() -> None:
    from app.plugins.executor import _schema_errors

    s = {"type": "object", "additionalProperties": False, "required": ["s"],
         "properties": {"s": {"type": "string", "pattern": "^a+$"}}}  # fmt: skip
    assert _schema_errors(s, {"s": "aaa"}) == []
    assert _schema_errors(s, {"s": "ab"}) == ["s"]
    assert _schema_errors(s, {"s": "a", "x": 1}) == [""]
    p = {"type": "object", "patternProperties": {"^n_": {"type": "integer"}},
         "additionalProperties": False}  # fmt: skip
    assert _schema_errors(p, {"n_a": 1}) == []
    assert _schema_errors(p, {"n_a": "x"}) != []
    assert _schema_errors(p, {"m": 1}) != []
    # a pattern RE2 cannot run (backreference) makes the stored schema unusable: fail closed
    assert _schema_errors({"type": "string", "pattern": "(a)\\1"}, "aa") is None


def test_sr08_whisper_transcription_is_a_guarded_model_call() -> None:
    import asyncio

    from app.core.config import Settings
    from app.services import transcribe

    with python_only_scope(run_id="r", step_id="s", plugin_ref="p@1.0.0"):
        with pytest.raises(PythonOnlyViolation):
            asyncio.run(transcribe.transcribe(Settings.model_construct(), b"", None))


def test_untrusted_isolation_cannot_be_lowered_by_configuration() -> None:
    import pydantic

    from app.core.config import Settings

    base = {"DATABASE_URL": "postgresql+asyncpg://u:p@h/d", "SECRET_KEY": "k" * 40}
    with pytest.raises(pydantic.ValidationError):
        Settings(**base, SANDBOX_MIN_ISOLATION_UNTRUSTED="runc_hardened")
    s = Settings(**base)
    assert s.SANDBOX_MIN_ISOLATION_UNTRUSTED == "runsc"
    assert s.SANDBOX_ENABLED is False
