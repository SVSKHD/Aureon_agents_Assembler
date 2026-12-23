"""Sandbox units without Docker: the container configuration and its invariants, the job
frame, the supervisor's job parsing, bundle unpacking and audit hook, the seccomp profile,
result mapping, the wire format, the launcher HTTP service and its client, and the
executor's mapping of sandbox outcomes."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from pydantic import SecretStr

from app.plugins import executor
from app.plugins.contract import ErrorClass
from app.runtime.policy import Isolation
from app.sandbox import launcher as L
from app.sandbox import supervisor as sup
from app.sandbox.client import HttpSandboxRunner
from app.sandbox.protocol import SandboxJob, SandboxLimits, SandboxResult
from app.sandbox.service import create_app
from app.sandbox.wire import job_from_wire, job_to_wire, result_from_wire, result_to_wire

ROOT = Path(__file__).resolve().parents[1]
SECCOMP = L.load_seccomp(ROOT / "sandbox" / "seccomp.json")
IMAGE = "aureon-sandbox:test"
TOKEN = "t" * 40


def _zip(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def _job(**kw: Any) -> SandboxJob:
    bundle = kw.pop("bundle", _zip({"plug.py": "def run(i, c):\n    return {}\n"}))
    return SandboxJob(
        job_id=kw.pop("job_id", uuid.uuid4()),
        plugin_ref="t.x@1.0.0",
        artifact_sha256=kw.pop("sha", hashlib.sha256(bundle).hexdigest()),
        bundle=bundle,
        entrypoint="plug:run",
        limits=kw.pop(
            "limits",
            SandboxLimits(
                timeout_seconds=5,
                cpu_seconds=3,
                cpus=0.5,
                memory_mb=128,
                pids=32,
                tmpfs_mb=16,
                max_output_bytes=10_000,
            ),
        ),
        isolation_required=kw.pop("iso", Isolation.runc_hardened),
        **kw,
    )


def _cfg(job: SandboxJob | None = None) -> dict[str, Any]:
    return L.build_container_config(
        job or _job(), image=IMAGE, runtime="runc", seccomp_json=SECCOMP, deadline_ts=1
    )


# --- container configuration ------------------------------------------------------------------


def test_built_config_satisfies_every_invariant() -> None:
    job = _job(labels={"run_id": "r1", "step_id": "s1", "execution_id": "e1", "evil": "x"},
               secrets={"API_KEY": SecretStr("s3cr3t")})  # fmt: skip
    cfg = _cfg(job)
    L._assert_hardened(cfg, image=IMAGE, seccomp_json=SECCOMP)
    hc = cfg["HostConfig"]
    assert cfg["Image"] == IMAGE and cfg["User"] == "65532:65532"
    assert hc["NetworkMode"] == "none" and cfg["NetworkDisabled"] is True
    assert hc["ReadonlyRootfs"] is True and hc["CapDrop"] == ["ALL"] and not hc["CapAdd"]
    assert "no-new-privileges:true" in hc["SecurityOpt"]
    assert hc["PidsLimit"] == 32 and hc["Memory"] == hc["MemorySwap"] == 128 * 1024 * 1024
    assert hc["NanoCpus"] == 500_000_000
    assert hc["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=16m,mode=1777"}
    assert hc["LogConfig"]["Type"] == "none" and hc["IpcMode"] == "none"
    assert not hc["Binds"] and not hc["Mounts"] and not hc["Devices"]
    assert cfg["Labels"]["aureon.sandbox"] == "1" and cfg["Labels"]["aureon.run_id"] == "r1"
    assert "aureon.evil" not in cfg["Labels"]
    # Secrets travel in the stdin frame only, never in the container definition.
    assert "s3cr3t" not in json.dumps(cfg)
    assert sorted(cfg["Env"]) == sorted(L.CONTAINER_ENV)


@pytest.mark.parametrize(
    ("path", "value", "problem"),
    [
        (("Image",), "python:3.12-slim", "image"),
        (("Entrypoint",), ["sh"], "entrypoint"),
        (("User",), "0", "user"),
        (("HostConfig", "NetworkMode"), "bridge", "network"),
        (("NetworkDisabled",), False, "network"),
        (("HostConfig", "ReadonlyRootfs"), False, "read-only"),
        (("HostConfig", "Privileged"), True, "privileged"),
        (("HostConfig", "CapDrop"), [], "capabilities"),
        (("HostConfig", "CapAdd"), ["SYS_ADMIN"], "capabilities"),
        (("HostConfig", "SecurityOpt"), ["seccomp=unconfined"], "no-new-privileges"),
        (("HostConfig", "PidsLimit"), None, "pids"),
        (("HostConfig", "MemorySwap"), -1, "memory"),
        (("HostConfig", "NanoCpus"), 0, "cpu"),
        (("HostConfig", "Tmpfs"), {"/tmp": "rw,size=16m"}, "noexec"),
        (("HostConfig", "Tmpfs"), {"/tmp": "rw,noexec,nosuid,nodev"}, "size-capped"),
        (("HostConfig", "Binds"), ["/:/host"], "Binds"),
        (("HostConfig", "Mounts"), [{"Type": "bind"}], "Mounts"),
        (("HostConfig", "Devices"), [{"PathOnHost": "/dev/kvm"}], "Devices"),
        (("HostConfig", "PidMode"), "host", "PidMode"),
        (("HostConfig", "IpcMode"), "host", "IpcMode"),
        (("HostConfig", "UsernsMode"), "host", "UsernsMode"),
        (("HostConfig", "LogConfig"), {"Type": "json-file"}, "LogConfig"),
        (("Env",), ["PATH=/bin", "API_KEY=x"], "environment"),
        (("Labels",), {}, "label"),
        (("HostConfig", "Runtime"), "kata", "runtime"),
        (("HostConfig", "PortBindings"), {"80/tcp": [{}]}, "ports"),
    ],
)
def test_every_invariant_violation_is_refused(
    path: tuple[str, ...], value: Any, problem: str
) -> None:
    cfg = copy.deepcopy(_cfg())
    target = cfg
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(L.SandboxConfigError, match=problem):
        L._assert_hardened(cfg, image=IMAGE, seccomp_json=SECCOMP)


def test_another_seccomp_profile_is_refused() -> None:
    with pytest.raises(L.SandboxConfigError, match="seccomp"):
        L._assert_hardened(_cfg(), image=IMAGE, seccomp_json=SECCOMP.replace("ERRNO", "LOG"))
    with pytest.raises(L.SandboxConfigError, match="image"):
        L._assert_hardened(_cfg(), image="", seccomp_json=SECCOMP)


# --- job frame and supervisor parsing ---------------------------------------------------------


def test_job_frame_round_trips_through_the_supervisor_parser() -> None:
    job = _job(input={"a": 1}, config={"b": 2}, secrets={"K": SecretStr("v")})
    frame = L.job_frame(job, memory_bytes=128 << 20)
    parsed = sup.parse_job(sup.read_job(io.BytesIO(frame)))
    assert parsed["bundle"] == job.bundle and parsed["sha256"] == job.artifact_sha256
    assert parsed["input"] == {"a": 1} and parsed["config"] == {"b": 2}
    assert parsed["secrets"] == {"K": "v"} and parsed["memory_bytes"] == 128 << 20


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        b"AUREON-JOB 2 2\n{}",
        b"AUREON-JOB 1 999999999\n",
        b"AUREON-JOB 1 10\n{}",
        b"AUREON-JOB 1 2\n[]",
        b"x" * 100,
    ],
)
def test_malformed_frames_are_rejected(frame: bytes) -> None:
    with pytest.raises(sup.JobError):
        sup.parse_job(sup.read_job(io.BytesIO(frame)))


def test_job_fields_are_validated() -> None:
    good = json.loads(L.job_frame(_job(), memory_bytes=128 << 20).split(b"\n", 1)[1])
    for key, bad in (
        ("entrypoint", "os:system; rm"),
        ("entrypoint", "../x:y"),
        ("sha256", "z" * 64),
        ("bundle_b64", "***"),
        ("secrets", {"K": 1}),
        ("input", []),
    ):
        job = dict(good, **{key: bad})
        with pytest.raises(sup.JobError):
            sup.parse_job(job)
    job = copy.deepcopy(good)
    job["limits"]["memory_bytes"] = 1
    with pytest.raises(sup.JobError):
        sup.parse_job(job)


# --- bundle unpacking -------------------------------------------------------------------------


def test_bundle_unpacks_read_only(tmp_path: Path) -> None:
    n = sup.unpack_bundle(_zip({"plug.py": "x = 1\n", "pkg/data.json": "{}"}), str(tmp_path / "b"))
    assert n == 2 and (tmp_path / "b" / "pkg" / "data.json").read_text() == "{}"
    assert oct((tmp_path / "b" / "plug.py").stat().st_mode & 0o777) == "0o400"


@pytest.mark.parametrize(
    "name", ["../evil.py", "/etc/passwd", "a/../../b", "a\\b.py", "lib.so", "x.pyc", ".hidden/.."]
)
def test_unsafe_members_are_rejected(tmp_path: Path, name: str) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo(name), "x")
    with pytest.raises(sup.JobError):
        sup.unpack_bundle(buf.getvalue(), str(tmp_path / "b"))


def test_duplicate_members_are_rejected(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z, pytest.warns(UserWarning):
        z.writestr("ok.py", "")
        z.writestr("ok.py", "again")
    with pytest.raises(sup.JobError, match="bundle_rejected"):
        sup.unpack_bundle(buf.getvalue(), str(tmp_path / "b"))


def test_symlinks_bombs_and_non_zips_are_rejected(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777) << 16
        z.writestr(info, "/etc/shadow")
    with pytest.raises(sup.JobError, match="bundle_rejected"):
        sup.unpack_bundle(buf.getvalue(), str(tmp_path / "a"))
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.txt", b"\0" * (2 << 20))
    with pytest.raises(sup.JobError):
        sup.unpack_bundle(bomb.getvalue(), str(tmp_path / "c"), max_bytes=1 << 20)
    many = _zip({f"f{i}.txt": "" for i in range(sup.MAX_BUNDLE_FILES + 1)})
    with pytest.raises(sup.JobError):
        sup.unpack_bundle(many, str(tmp_path / "d"))
    with pytest.raises(sup.JobError):
        sup.unpack_bundle(b"not a zip", str(tmp_path / "e"))


# --- the audit hook (called directly: never installed in the test process) -------------------


def _hook() -> tuple[Any, list[tuple[str, str]]]:
    seen: list[tuple[str, str]] = []
    hook = sup.make_audit_hook(
        lambda e, d: seen.append((e, d)),
        read_roots=("/sb/bundle", "/sb/scratch", "/usr/lib/python3.12"),
        write_roots=("/sb/scratch",),
        cwd="/sb/scratch",
    )
    return hook, seen


@pytest.mark.parametrize(
    ("event", "args"),
    [
        ("subprocess.Popen", ("id", ["id"], None, None)),
        ("os.system", (b"id",)),
        ("os.exec", ("/bin/sh", ["sh"], None)),
        ("os.posix_spawn", ("/bin/sh", ["sh"], None)),
        ("socket.__new__", (None, 2, 1, 0)),
        ("socket.connect", (None, ("1.1.1.1", 53))),
        ("ctypes.dlopen", ("libc.so.6",)),
        ("gc.get_referrers", ()),
        ("import", ("_posixsubprocess", None, [], [], [])),
        ("import", ("socket", None, [], [], [])),
        ("import", ("ctypes.util", None, [], [], [])),
        ("open", ("/etc/shadow", "r", 0)),
        ("open", ("/proc/1/environ", "rb", 0)),
        ("open", ("../../etc/passwd", "r", 0)),
        ("open", ("/sb/bundle/plug.py", "w", 0)),
        ("open", ("/sb/scratch/../bundle/x", "a", 0)),
        ("os.remove", ("/sb/bundle/plug.py", -1)),
        ("os.rename", ("/sb/scratch/a", "/etc/a", -1, -1)),
        ("os.listdir", ("/",)),
        ("sys.addaudithook", ()),
        ("resource.setrlimit", (0, (1, 1))),
        ("mmap.__new__", (5, 100, 1, 1, 0)),
    ],
)
def test_hook_denies(event: str, args: tuple[Any, ...]) -> None:
    hook, seen = _hook()
    with pytest.raises(sup.SandboxPolicyError):
        hook(event, args)
    assert seen and seen[0][0] == event


@pytest.mark.parametrize(
    ("event", "args"),
    [
        ("open", ("/sb/bundle/plug.py", "r", 0)),
        ("open", ("/usr/lib/python3.12/json/__init__.py", "rb", 0)),
        ("open", ("/sb/scratch/out.txt", "w", 0)),
        ("open", ("out.txt", "w", 0)),  # relative to the scratch cwd
        ("open", (3, "rb", 0)),  # an already open descriptor
        ("import", ("json", None, [], [], [])),
        ("os.listdir", ("/sb/bundle",)),
        ("os.mkdir", ("/sb/scratch/d", 0o700, -1)),
        ("mmap.__new__", (-1, 100, 1, 3, 0)),
        ("os.fork", ()),
        ("compile", (b"1", "<x>")),
    ],
)
def test_hook_allows(event: str, args: tuple[Any, ...]) -> None:
    hook, seen = _hook()
    hook(event, args)
    assert not seen


def test_supervisor_loads_none_of_the_denied_modules() -> None:
    code = (
        "import importlib.util as u, sys\n"
        f"s = u.spec_from_file_location('sup', {str(ROOT / 'app/sandbox/supervisor.py')!r})\n"
        "m = u.module_from_spec(s); s.loader.exec_module(m)\n"
        "print(sorted(n for n in sys.modules if n.split('.')[0] in m.DENIED_MODULES))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True,
                         check=True)  # fmt: skip
    assert out.stdout.strip() == "[]"


def test_supervisor_refuses_to_run_outside_a_container() -> None:
    """kill(-1) would signal every process of the user: main() requires PID 1."""
    out = subprocess.run(
        [sys.executable, "-I", "-S", str(ROOT / "app/sandbox/supervisor.py")],
        input=b"", capture_output=True, check=False,
    )  # fmt: skip
    assert json.loads(out.stdout)["error_code"] == "not_pid1" and out.returncode == 2


# --- seccomp ----------------------------------------------------------------------------------


def test_seccomp_profile_is_generated_from_the_pinned_upstream() -> None:
    out = subprocess.run([sys.executable, str(ROOT / "sandbox" / "build_seccomp.py"), "--check"],
                         capture_output=True, text=True, check=False)  # fmt: skip
    assert out.returncode == 0, out.stderr


def test_seccomp_profile_denies_the_dangerous_syscalls() -> None:
    sys.path.insert(0, str(ROOT / "sandbox"))
    try:
        import build_seccomp as bs
    finally:
        sys.path.pop(0)
    profile = json.loads((ROOT / "sandbox" / "seccomp.json").read_text())
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    allowed = bs.allowed_names(profile)
    for name in ("ptrace", "process_vm_readv", "process_vm_writev", "keyctl", "add_key",
                 "request_key", "bpf", "userfaultfd", "perf_event_open", "io_uring_setup",
                 "io_uring_enter", "io_uring_register", "mount", "umount2", "unshare", "setns",
                 "kexec_load", "kexec_file_load", "open_by_handle_at", "init_module",
                 "finit_module", "clone3", "memfd_create", "execveat"):  # fmt: skip
        assert name not in allowed, name
    clone3 = [r for r in profile["syscalls"] if r["names"] == ["clone3"]]
    assert clone3 and clone3[0]["action"] == "SCMP_ACT_ERRNO" and clone3[0]["errnoRet"] == 38
    clone = [r for r in profile["syscalls"] if r["names"] == ["clone"]]
    assert clone and all(r.get("args") for r in clone)  # namespace flags masked out
    personality = {
        r["args"][0]["value"] for r in profile["syscalls"] if r["names"] == ["personality"]
    }
    assert personality == {0, 0xFFFFFFFF}
    families = {r["args"][0]["value"] for r in profile["syscalls"] if r["names"] == ["socket"]}
    assert families == {1, 2, 10}
    assert not any((r.get("includes") or {}).get("caps") for r in profile["syscalls"])


# --- result mapping ---------------------------------------------------------------------------


def _res(sup_out: dict[str, Any] | None, **kw: Any) -> SandboxResult:
    args: dict[str, Any] = {
        "isolation": Isolation.runc_hardened, "sandbox_id": "abc", "exit_code": 0,
        "oom_killed": False, "killed": None, "overflow": False, "wall_ms": 5, "stderr": b"",
        "timings": {},
    }  # fmt: skip
    args.update(kw)
    return L.result_from_supervisor(sup_out, **args)


def test_result_mapping() -> None:
    ok = _res({"protocol": 1, "status": "succeeded", "output": {"a": 1}, "cpu_ms": 3,
               "peak_memory_bytes": 1024, "violations": []})  # fmt: skip
    assert ok.status == "succeeded" and ok.output == {"a": 1} and ok.resource_source == "rusage"
    assert _res(None, killed="timeout").status == "timed_out"
    assert _res(None, killed="cancelled").status == "cancelled"
    assert _res(None, overflow=True).error_code == "output_too_large"
    oom = _res(None, oom_killed=True, exit_code=137)
    assert (oom.status, oom.error_code, oom.resource_source) == (
        "resource_exhausted",
        "memory_limit",
        "unknown",
    )
    crash = _res(None, exit_code=1)
    assert crash.status == "failed" and crash.failure_kind == "internal"
    plug = _res({"protocol": 1, "status": "failed", "kind": "plugin", "error_code": "empty",
                 "error_message": "password=hunter2"})  # fmt: skip
    assert plug.failure_kind == "plugin" and "hunter2" not in (plug.error_message or "")
    weird = _res({"protocol": 1, "status": "pwned"})
    assert weird.status == "failed" and weird.error_code == "supervisor_error"
    assert L.parse_supervisor_line(b'noise\n{"protocol": 1, "status": "x"}\n') is not None
    assert L.parse_supervisor_line(b'{"status": "succeeded"}\n') is None  # no protocol


# --- wire, service, client --------------------------------------------------------------------


def test_wire_round_trip_keeps_bytes_and_secrets() -> None:
    job = _job(secrets={"K": SecretStr("v")})
    back = job_from_wire(json.loads(json.dumps(job_to_wire(job))))
    assert back.bundle == job.bundle and back.secrets["K"].get_secret_value() == "v"
    assert result_from_wire(result_to_wire(SandboxResult(status="refused"))).status == "refused"


class FakeRunner:
    def __init__(self) -> None:
        self.jobs: list[SandboxJob] = []
        self.block = False
        self.last_probe_problem = None

    async def available_isolation(self) -> Isolation | None:
        return Isolation.runc_hardened

    async def run(
        self, job: SandboxJob, *, cancelled: asyncio.Event | None = None
    ) -> SandboxResult:
        self.jobs.append(job)
        if self.block and cancelled is not None:
            await asyncio.wait_for(cancelled.wait(), 10)
            return SandboxResult(status="cancelled", error_code="cancelled")
        return SandboxResult(
            status="succeeded", output={"ok": True}, isolation=Isolation.runc_hardened
        )


async def test_service_requires_the_token_and_runs_jobs() -> None:
    runner = FakeRunner()
    app = create_app(runner, TOKEN)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://l") as c:
        assert (await c.get("/v1/health")).status_code == 401
        bad = {"Authorization": "Bearer " + "x" * 40}
        assert (await c.post("/v1/run", json={}, headers=bad)).status_code == 401
        good = {"Authorization": f"Bearer {TOKEN}"}
        h = (await c.get("/v1/health", headers=good)).json()
        assert h["ok"] is True and h["isolation"] == "runc_hardened"
        assert (await c.post("/v1/run", content=b"{", headers=good)).status_code == 422
        r = await c.post("/v1/run", json=job_to_wire(_job()), headers=good)
        assert r.status_code == 200 and r.json()["status"] == "succeeded"
        big = await c.post(
            "/v1/run", content=b"x" * 10, headers={**good, "content-length": str(64 << 20)}
        )
        assert big.status_code == 413
    with pytest.raises(ValueError):
        create_app(runner, "short")


async def test_client_maps_results_and_cancels() -> None:
    runner = FakeRunner()
    app = create_app(runner, TOKEN)
    client = HttpSandboxRunner("http://l", TOKEN, transport=httpx.ASGITransport(app=app))
    assert await client.available_isolation() is Isolation.runc_hardened
    assert (await client.run(_job())).status == "succeeded"
    runner.block = True
    ev = asyncio.Event()
    task = asyncio.create_task(client.run(_job(), cancelled=ev))
    await asyncio.sleep(0.2)
    ev.set()
    res = await asyncio.wait_for(task, 15)
    assert res.status == "cancelled"
    await client.aclose()
    wrong = HttpSandboxRunner("http://l", "w" * 40, transport=httpx.ASGITransport(app=app))
    assert await wrong.available_isolation() is None
    assert (await wrong.run(_job())).error_code == "launcher_unauthorized"
    await wrong.aclose()

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    down = HttpSandboxRunner("http://l", TOKEN, transport=httpx.MockTransport(refuse))
    assert await down.available_isolation() is None
    assert (await down.run(_job())).error_code == "launcher_unavailable"
    await down.aclose()

    def lost(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset", request=request)

    gone = HttpSandboxRunner("http://l", TOKEN, transport=httpx.MockTransport(lost))
    r = await gone.run(_job())
    assert (r.status, r.error_code, r.failure_kind) == ("failed", "launcher_lost", "internal")
    await gone.aclose()


async def test_launcher_refuses_before_any_container_exists() -> None:
    class NoDocker(L.DockerAPI):
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def info(self) -> dict[str, Any]:
            self.calls.append("info")
            return {"Runtimes": {"runc": {}}, "SecurityOptions": ["name=seccomp,profile=builtin"]}

        async def image(self, name: str) -> dict[str, Any] | None:
            return {"Id": "sha256:x"}

        async def create(self, name: str, config: dict[str, Any]) -> str:
            self.calls.append("create")
            raise AssertionError("must not create")

        async def aclose(self) -> None:
            return None

    api = NoDocker()
    la = L.DockerSandboxLauncher(L.LauncherConfig(image=IMAGE, runtime="runsc"), api=api)
    assert await la.available_isolation() is Isolation.runc_hardened  # runsc not registered
    bad = await la.run(_job(sha="0" * 64))
    assert (bad.status, bad.error_code) == ("refused", "integrity_mismatch")
    weak = await la.run(_job(iso=Isolation.runsc))
    assert (weak.status, weak.error_code) == ("refused", "isolation_insufficient")
    assert "create" not in api.calls
    none = L.DockerSandboxLauncher(L.LauncherConfig(image=""), api=api)
    assert (
        await none.available_isolation() is None
        and none.last_probe_problem == "image_not_configured"
    )


# --- executor mapping -------------------------------------------------------------------------


class _Row:
    output_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
        "additionalProperties": False,
    }


def _apply(res: SandboxResult, max_out: int = 1000) -> executor._Run:
    run = executor._Run()
    traits = executor._Traits("t.x@1.0.0", True, True, executor.SideEffect.none, max_out)
    executor._apply_sandbox_result(run, res, traits, _Row())  # type: ignore[arg-type]
    return run


@pytest.mark.parametrize(
    ("res", "cls", "code"),
    [
        (SandboxResult(status="succeeded", output={"n": "x"}), ErrorClass.invalid_output,
         "output_contract_violation"),
        (SandboxResult(status="succeeded", output={"n": 1, "extra": 2}), ErrorClass.invalid_output,
         "output_contract_violation"),
        (SandboxResult(status="failed", error_code="empty", failure_kind="plugin"),
         ErrorClass.plugin_error, "empty"),
        (SandboxResult(status="failed", error_code="ValueError", failure_kind="exception"),
         ErrorClass.internal_error, "ValueError"),
        (SandboxResult(status="failed", error_code="launcher_lost", failure_kind="internal"),
         ErrorClass.internal_error, "launcher_lost"),
        (SandboxResult(status="timed_out", error_code="cpu_limit"), ErrorClass.timeout,
         "cpu_limit"),
        (SandboxResult(status="cancelled"), ErrorClass.cancelled, "cancelled"),
        (SandboxResult(status="resource_exhausted", error_code="memory_limit"),
         ErrorClass.resource_exhausted, "memory_limit"),
        (SandboxResult(status="policy_violation", error_code="policy_violation",
                       violations=["open:/etc/shadow"]), ErrorClass.policy_violation,
         "policy_violation"),
        (SandboxResult(status="refused", error_code="isolation_insufficient"),
         ErrorClass.isolation_unavailable, "isolation_insufficient"),
        (SandboxResult(status="refused", error_code="integrity_mismatch"),
         ErrorClass.integrity_error, "integrity_mismatch"),
    ],
)  # fmt: skip
def test_executor_maps_sandbox_outcomes(res: SandboxResult, cls: ErrorClass, code: str) -> None:
    run = _apply(res)
    assert run.failure is not None and (run.failure.cls, run.failure.code) == (cls, code)
    assert run.not_started is (res.status == "refused")


def test_executor_accepts_valid_output_and_enforces_its_size() -> None:
    ok = _apply(SandboxResult(status="succeeded", output={"n": 1}, cpu_ms=4, peak_memory_bytes=8,
                              resource_source="rusage", isolation=Isolation.runc_hardened,
                              sandbox_id="abc"))  # fmt: skip
    assert ok.failure is None and ok.output == {"n": 1}
    assert (ok.isolation, ok.sandbox_id, ok.cpu_ms, ok.resource_source) == (
        "runc_hardened", "abc", 4, "rusage")  # fmt: skip
    big = _apply(SandboxResult(status="succeeded", output={"n": 10**600}), max_out=100)
    assert big.failure is not None and big.failure.cls is ErrorClass.output_too_large
    unmeasured = _apply(SandboxResult(status="timed_out", error_code="wall_timeout"))
    assert unmeasured.cpu_ms is None and unmeasured.resource_source == "unknown"


def test_schema_errors_name_fields_only() -> None:
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
              "additionalProperties": False}  # fmt: skip
    assert executor._schema_errors(schema, {"text": "a"}) == []
    assert executor._schema_errors(schema, {"text": 1}) == ["text"]
    assert executor._schema_errors(schema, {}) == ["text"]
    assert executor._schema_errors({"type": "nonsense"}, {}) is None  # invalid schema: closed
    assert "hunter2" not in executor._schema_message(
        executor._schema_errors(schema, {"text": 5}) or []
    )


def test_hook_events_are_documented_by_base64_free_frames() -> None:
    """The frame carries the bundle base64-encoded exactly once (no double encoding)."""
    job = _job()
    body = json.loads(L.job_frame(job, memory_bytes=1 << 27).split(b"\n", 1)[1])
    assert base64.b64decode(body["bundle_b64"]) == job.bundle


# --- SR-09: the launcher's Docker API allowlist ----------------------------------------------

CID = "a" * 64


def _api() -> L.DockerAPI:
    return L.DockerAPI("/nonexistent.sock", allowed_image=IMAGE)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", f"/containers/{CID}/exec"),
        ("POST", "/images/create"),
        ("POST", "/build"),
        ("POST", "/volumes/create"),
        ("POST", "/networks/create"),
        ("GET", f"/containers/{CID}/archive"),
        ("PUT", f"/containers/{CID}/archive"),
        ("POST", f"/containers/{CID}/update"),
        ("POST", "/commit"),
        ("POST", "/plugins/pull"),
        ("POST", "/swarm/init"),
        ("DELETE", "/images/x"),
        ("POST", "/containers/../exec"),
        ("POST", "/containers/abc/start"),  # not a full id
    ],
)
def test_sr09_allowlist_refuses_other_engine_calls(method: str, path: str) -> None:
    with pytest.raises(L.DockerRequestRefused):
        _api()._guard(method, path)


def test_sr09_container_ops_only_on_owned_ids() -> None:
    api = _api()
    with pytest.raises(L.DockerRequestRefused, match="not created by this launcher"):
        api._guard("POST", f"/containers/{CID}/start")
    api.adopt(CID)
    api._guard("POST", f"/containers/{CID}/start")
    api._guard("DELETE", f"/containers/{CID}")
    with pytest.raises(L.DockerRequestRefused):
        api.adopt("../../x")


def test_sr09_create_name_listing_and_image_are_pinned() -> None:
    api = _api()
    api._guard("POST", "/containers/create", {"name": f"{L.NAME_PREFIX}{'0' * 12}-abcdef"})
    with pytest.raises(L.DockerRequestRefused, match="name"):
        api._guard("POST", "/containers/create", {"name": "aureon-api"})
    with pytest.raises(L.DockerRequestRefused, match="label"):
        api._guard("GET", "/containers/json", {"all": "true"})
    api._guard("GET", "/containers/json", {"filters": f'{{"label": ["{L.LABEL}=1"]}}'})
    with pytest.raises(L.DockerRequestRefused, match="image"):
        api._guard("GET", "/images/postgres%3A17/json")


def test_sr09_create_body_guard_accepts_the_built_config() -> None:
    L.guard_create_body(_cfg(), allowed_image=IMAGE)


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda c: c["HostConfig"].__setitem__("Binds", ["/:/host"]), "Binds"),
        (lambda c: c["HostConfig"].__setitem__("Privileged", True), "Privileged"),
        (lambda c: c["HostConfig"].__setitem__("PidMode", "host"), "PidMode"),
        (lambda c: c["HostConfig"].__setitem__("NetworkMode", "host"), "NetworkMode"),
        (lambda c: c["HostConfig"].__setitem__("CapAdd", ["SYS_ADMIN"]), "CapAdd"),
        (lambda c: c["HostConfig"].__setitem__("Runtime", "kata"), "Runtime"),
        (lambda c: c["HostConfig"].__setitem__("CgroupParent", "/"), "host keys"),
        (lambda c: c["HostConfig"].__setitem__("SecurityOpt", ["seccomp=unconfined"]), "Security"),
        (lambda c: c.__setitem__("Image", "alpine"), "image"),
        (lambda c: c.__setitem__("User", "0"), "User"),
        (lambda c: c.__setitem__("Volumes", {"/x": {}}), "top-level"),
    ],
)
def test_sr09_create_body_guard_refuses_weakening(mutate: Any, needle: str) -> None:
    cfg = _cfg()
    mutate(cfg)
    with pytest.raises(L.DockerRequestRefused, match=needle):
        L.guard_create_body(cfg, allowed_image=IMAGE)
