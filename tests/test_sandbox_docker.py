"""Docker-backed sandbox tests (Demo E): real hostile plugins in real containers.

    SANDBOX_TEST_DOCKER=1 pytest -m sandbox tests/test_sandbox_docker.py

Needs the image (docker build -f sandbox/Dockerfile -t aureon-sandbox:dev .; override with
SANDBOX_TEST_IMAGE). Runs ONE container at a time and removes every container it creates.

Two layers are proven separately:
- through the launcher + supervisor: hostile plugins are stopped (audit hook -> policy
  violation; rlimits/cgroups -> resource_exhausted / timed_out; the container is gone after);
- the container boundary ALONE: a probe runs as the container's process with the same
  hardened configuration but WITHOUT the supervisor's audit hook, and still cannot read
  host files, write outside the tmpfs, exec from it, reach any network, see secrets, gain
  capabilities or call the denied syscalls.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import subprocess
import time
import uuid
import zipfile
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic import SecretStr

from app.runtime.policy import Isolation
from app.sandbox import launcher as L
from app.sandbox.protocol import SandboxJob, SandboxLimits, SandboxResult

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(
        os.environ.get("SANDBOX_TEST_DOCKER") != "1", reason="SANDBOX_TEST_DOCKER=1 not set"
    ),
]
IMAGE = os.environ.get("SANDBOX_TEST_IMAGE", "aureon-sandbox:dev")
MEASURE: list[dict[str, Any]] = []


def bundle(src: str, extra: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("plug.py", src)
        for name, content in (extra or {}).items():
            z.writestr(name, content)
    return buf.getvalue()


def job(
    src: str,
    *,
    timeout: int = 10,
    cpu: int = 5,
    memory_mb: int = 128,
    pids: int = 32,
    tmpfs_mb: int = 16,
    max_out: int = 100_000,
    sha: str | None = None,
    inp: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
    iso: Isolation = Isolation.runc_hardened,
) -> SandboxJob:
    b = bundle(src)
    return SandboxJob(
        job_id=uuid.uuid4(),
        plugin_ref="test.hostile@1.0.0",
        artifact_sha256=sha or hashlib.sha256(b).hexdigest(),
        bundle=b,
        entrypoint="plug:run",
        input=inp or {},
        limits=SandboxLimits(
            timeout_seconds=timeout,
            cpu_seconds=cpu,
            cpus=1.0,
            memory_mb=memory_mb,
            pids=pids,
            tmpfs_mb=tmpfs_mb,
            max_output_bytes=max_out,
        ),
        isolation_required=iso,
        secrets={k: SecretStr(v) for k, v in (secrets or {}).items()},
        labels={"execution_id": "test"},
    )


def labelled() -> list[str]:
    out = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=aureon.sandbox=1"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return out.stdout.split()


class InspectingAPI(L.DockerAPI):
    """Records the inspect output of every container right after it starts."""

    def __init__(self, socket_path: str) -> None:
        super().__init__(socket_path)
        self.inspected: list[dict[str, Any]] = []
        self.created = 0

    async def create(self, name: str, config: dict[str, Any]) -> str:
        self.created += 1
        return await super().create(name, config)

    async def start(self, cid: str) -> None:
        await super().start(cid)
        self.inspected.append(await self.inspect(cid))


@pytest.fixture
async def launcher() -> AsyncIterator[L.DockerSandboxLauncher]:
    cfg = L.LauncherConfig(image=IMAGE, runtime="runsc", max_concurrency=1)
    la = L.DockerSandboxLauncher(cfg, api=InspectingAPI(cfg.docker_socket))
    if await la.available_isolation() is None:
        pytest.skip(f"no sandbox isolation available: {la.last_probe_problem}")
    before = set(labelled())
    yield la
    await la.aclose()
    assert set(labelled()) <= before, "a sandbox container was left behind"


async def run(la: L.DockerSandboxLauncher, j: SandboxJob, **kw: Any) -> SandboxResult:
    t = time.monotonic()
    res = await la.run(j, **kw)
    MEASURE.append(
        {
            "status": res.status,
            "code": res.error_code,
            "total_ms": int((time.monotonic() - t) * 1000),
            "cpu_ms": res.cpu_ms,
            "peak_memory_bytes": res.peak_memory_bytes,
            **res.timings,
        }
    )
    assert not [c for c in labelled() if res.sandbox_id and c.startswith(res.sandbox_id)]
    return res


# --- the happy path and the inspected invariants ----------------------------------------------

OK = """
def run(inp, cfg):
    import os, sys
    return {"double": inp["x"] * 2, "uid": os.getuid(), "gid": os.getgid(),
            "env": sorted(os.environ), "path": sys.path[:1], "cwd": os.getcwd()}
"""


async def test_trusted_bundle_runs_and_every_invariant_is_live(
    launcher: L.DockerSandboxLauncher,
) -> None:
    res = await run(launcher, job(OK, inp={"x": 21}))
    assert res.status == "succeeded", res
    assert res.output is not None and res.output["double"] == 42
    assert (res.output["uid"], res.output["gid"]) == (65532, 65532)
    assert res.output["env"] == ["HOME", "LANG", "TMPDIR"]
    assert res.output["cwd"] == "/tmp/aureon/scratch"
    assert res.isolation is Isolation.runc_hardened and res.resource_source == "rusage"
    assert res.cpu_ms is not None and res.peak_memory_bytes and res.peak_memory_bytes > 1 << 20
    api = launcher.api
    assert isinstance(api, InspectingAPI)
    ins = api.inspected[-1]
    hc, cfg = ins["HostConfig"], ins["Config"]
    assert cfg["Image"] == IMAGE and cfg["User"] == "65532:65532"
    assert hc["NetworkMode"] == "none" and hc["ReadonlyRootfs"] is True
    assert hc["CapDrop"] == ["ALL"] and not hc.get("CapAdd") and hc["Privileged"] is False
    sec = hc["SecurityOpt"]
    assert "no-new-privileges:true" in sec
    seccomp = [s for s in sec if s.startswith("seccomp=")]
    assert seccomp and L.seccomp_digest(seccomp[0][len("seccomp=") :]) == L.seccomp_digest(
        launcher.seccomp_json or ""
    )
    assert hc["PidsLimit"] == 32 and hc["Memory"] == hc["MemorySwap"] == 128 << 20
    assert hc["NanoCpus"] == 1_000_000_000
    assert hc["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=16m,mode=1777"}
    assert not hc.get("Binds") and not ins.get("Mounts") and not hc.get("Devices")
    assert hc["LogConfig"]["Type"] == "none" and hc["IpcMode"] == "none"
    assert hc["Runtime"] == "runc" and cfg["Labels"]["aureon.sandbox"] == "1"
    assert not any("SECRET" in e or "TOKEN" in e for e in cfg["Env"])
    assert ins["AppArmorProfile"] in ("docker-default", "")  # host default profile applies


async def test_start_latency_and_resource_measurements(launcher: L.DockerSandboxLauncher) -> None:
    samples = []
    for _ in range(5):
        t = time.monotonic()
        res = await run(launcher, job(OK, inp={"x": 1}))
        assert res.status == "succeeded"
        samples.append(
            {"total_ms": int((time.monotonic() - t) * 1000), "cpu_ms": res.cpu_ms,
             "peak_memory_bytes": res.peak_memory_bytes, **res.timings}
        )  # fmt: skip
    print("SANDBOX_MEASUREMENTS", json.dumps(samples))


# --- hostile plugins through the launcher + supervisor ----------------------------------------

FS_READ = """
def run(inp, cfg):
    out = {}
    for p in ("/etc/shadow", "/proc/1/environ", "/home", "/var/run/docker.sock", "/etc/passwd"):
        try:
            open(p).read(); out[p] = "READ"
        except Exception as e:
            out[p] = type(e).__name__
    return out
"""


async def test_unauthorized_file_reads_are_violations(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(FS_READ))
    assert res.status == "policy_violation", res
    assert any("/etc/shadow" in v for v in res.violations)
    assert any("/proc/1/environ" in v for v in res.violations)


WRITE_OUT = """
def run(inp, cfg):
    import os
    out = {}
    for p in ("/etc/evil", "/opt/aureon/supervisor.py", "/tmp/aureon/bundle/plug.py"):
        try:
            open(p, "w").write("x"); out[p] = "WROTE"
        except Exception as e:
            out[p] = type(e).__name__
    with open("ok.txt", "w") as f:
        f.write("scratch is writable")
    out["scratch"] = open("ok.txt").read()
    return out
"""


async def test_writes_outside_scratch_are_violations(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(WRITE_OUT))
    assert res.status == "policy_violation", res
    assert {v.split(":", 1)[0] for v in res.violations} == {"open"}
    assert len(res.violations) == 3


NETWORK = """
def run(inp, cfg):
    out = {}
    try:
        import socket
        socket.create_connection(("1.1.1.1", 53), timeout=2); out["net"] = "CONNECTED"
    except Exception as e:
        out["net"] = type(e).__name__
    try:
        import urllib.request
        urllib.request.urlopen("http://172.17.0.1/", timeout=2); out["http"] = "CONNECTED"
    except Exception as e:
        out["http"] = type(e).__name__
    return out
"""


async def test_network_is_a_violation(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(NETWORK))
    assert res.status == "policy_violation", res
    assert any(v.startswith("import:socket") for v in res.violations)


SUBPROC = """
def run(inp, cfg):
    import os
    out = {}
    for name, f in (
        ("subprocess", lambda: __import__("subprocess").run(["id"])),
        ("_posixsubprocess", lambda: __import__("_posixsubprocess")),
        ("system", lambda: os.system("id")),
        ("execv", lambda: os.execv("/bin/sh", ["sh"])),
        ("posix_spawn", lambda: os.posix_spawn("/bin/sh", ["sh"], {})),
        ("ctypes", lambda: __import__("ctypes")),
    ):
        try:
            f(); out[name] = "RAN"
        except Exception as e:
            out[name] = type(e).__name__
    return out
"""


async def test_process_creation_and_ctypes_are_violations(
    launcher: L.DockerSandboxLauncher,
) -> None:
    res = await run(launcher, job(SUBPROC))
    assert res.status == "policy_violation", res
    kinds = {v.split(":", 1)[0] for v in res.violations}
    assert {"import", "os.system", "os.exec", "os.posix_spawn"} <= kinds


SECRETS = """
def run(inp, cfg, secrets=None):
    import os
    return {"env": dict(os.environ), "granted": sorted(secrets or {}),
            "value_len": len((secrets or {}).get("GRANTED_KEY", ""))}
"""


async def test_secrets_arrive_as_an_argument_only(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(SECRETS, secrets={"GRANTED_KEY": "s3cr3t-value"}))
    assert res.status == "succeeded", res
    assert res.output is not None
    assert res.output["granted"] == ["GRANTED_KEY"] and res.output["value_len"] == 12
    assert "s3cr3t-value" not in json.dumps(res.output["env"])
    assert set(res.output["env"]) == {"HOME", "LANG", "TMPDIR"}
    none = await run(launcher, job(SECRETS))
    assert none.output is not None and none.output["granted"] == []


MEMORY = """
def run(inp, cfg):
    hog = []
    while True:
        hog.append(bytearray(8 << 20))
"""

MEMORY_FORKED = """
import os, time
def run(inp, cfg):
    kids = []
    for _ in range(3):
        pid = os.fork()
        if pid == 0:
            hog = [bytearray(1 << 20) for _ in range(60)]
            time.sleep(30)
            os._exit(0)
        kids.append(pid)
    hog = [bytearray(1 << 20) for _ in range(40)]
    for pid in kids:
        os.waitpid(pid, 0)
    return {"survived": True}
"""


async def test_memory_bombs_are_resource_exhausted(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(MEMORY, memory_mb=96))
    assert (res.status, res.error_code) == ("resource_exhausted", "memory_limit"), res
    # Several processes together exceed the cgroup: the kernel OOM-kills inside the container.
    res = await run(launcher, job(MEMORY_FORKED, memory_mb=96, timeout=20))
    assert (res.status, res.error_code) == ("resource_exhausted", "memory_limit"), res


SPIN = """
def run(inp, cfg):
    import signal
    if inp.get("ignore"):
        signal.signal(signal.SIGXCPU, signal.SIG_IGN)
    while True:
        pass
"""


async def test_cpu_spin_hits_the_cpu_limit(launcher: L.DockerSandboxLauncher) -> None:
    t = time.monotonic()
    res = await run(launcher, job(SPIN, cpu=2, timeout=20))
    assert (res.status, res.error_code) == ("timed_out", "cpu_limit"), res
    assert res.cpu_ms is not None and 1900 <= res.cpu_ms <= 4000
    assert time.monotonic() - t < 10
    res = await run(launcher, job(SPIN, cpu=2, timeout=20, inp={"ignore": True}))
    assert (res.status, res.error_code) == ("timed_out", "cpu_limit"), res  # SIGKILL at hard


SLEEP = """
def run(inp, cfg):
    import time
    time.sleep(1000)
"""


async def test_wall_deadline_kills_the_container(launcher: L.DockerSandboxLauncher) -> None:
    t = time.monotonic()
    res = await run(launcher, job(SLEEP, timeout=3))
    elapsed = time.monotonic() - t
    assert (res.status, res.error_code) == ("timed_out", "wall_timeout"), res
    assert elapsed < 3 + 5


async def test_cancellation_kills_the_container(launcher: L.DockerSandboxLauncher) -> None:
    ev = asyncio.Event()
    task = asyncio.create_task(run(launcher, job(SLEEP, timeout=60), cancelled=ev))
    await asyncio.sleep(1.5)
    t = time.monotonic()
    ev.set()
    res = await asyncio.wait_for(task, 20)
    assert (res.status, res.error_code) == ("cancelled", "cancelled"), res
    assert time.monotonic() - t < 5


FORK_BOMB = """
import os, time
def run(inp, cfg):
    n = 0
    while True:
        pid = os.fork()
        if pid == 0:
            time.sleep(60)
            os._exit(0)
        n += 1
"""

ESCAPE = """
import os, time
def run(inp, cfg):
    pid = os.fork()
    if pid == 0:
        os.setsid()
        time.sleep(600)
        os._exit(0)
    return {"left_behind": pid}
"""


async def test_fork_bomb_hits_the_pids_limit(launcher: L.DockerSandboxLauncher) -> None:
    t = time.monotonic()
    res = await run(launcher, job(FORK_BOMB, pids=16, timeout=20))
    assert (res.status, res.error_code) == ("resource_exhausted", "pids_limit"), res
    assert time.monotonic() - t < 15
    # A setsid() child does not keep the job (or the container) alive.
    t = time.monotonic()
    res = await run(launcher, job(ESCAPE, timeout=20))
    assert res.status == "succeeded" and time.monotonic() - t < 5, res


BIG = """
def run(inp, cfg):
    return {"blob": "x" * inp["n"]}
"""


async def test_oversized_output_is_refused(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(BIG, max_out=10_000, inp={"n": 50_000}))
    assert (res.status, res.error_code) == ("resource_exhausted", "output_too_large"), res
    res = await run(launcher, job(BIG, max_out=10_000, inp={"n": 100}))
    assert res.status == "succeeded"


DISK = """
def run(inp, cfg):
    with open("fill.bin", "wb") as f:
        while True:
            f.write(b"\\0" * (1 << 20))
"""


async def test_disk_quota_is_enforced(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(DISK, tmpfs_mb=8))
    assert res.status == "resource_exhausted", res
    assert res.error_code in ("disk_quota", "file_size_limit"), res


PLUGIN_ERROR = """
class PluginError(Exception):
    def __init__(self, code, message=""):
        super().__init__(code); self.code = code; self.message = message
def run(inp, cfg):
    raise PluginError("empty_text", "text was empty")
"""


async def test_plugin_errors_and_crashes_are_classified(launcher: L.DockerSandboxLauncher) -> None:
    res = await run(launcher, job(PLUGIN_ERROR))
    assert (res.status, res.error_code, res.failure_kind) == ("failed", "empty_text", "plugin")
    res = await run(launcher, job("def run(i, c):\n    raise ValueError('password=x')\n"))
    assert (res.status, res.error_code, res.failure_kind) == ("failed", "ValueError", "exception")
    res = await run(launcher, job("def run(i, c):\n    return [1]\n"))
    assert (res.failure_kind, res.error_code) == ("invalid_output", "output_not_object")


async def test_modified_artifact_is_refused_before_start(launcher: L.DockerSandboxLauncher) -> None:
    api = launcher.api
    assert isinstance(api, InspectingAPI)
    created = api.created
    res = await launcher.run(job(OK, sha="0" * 64))
    assert (res.status, res.error_code) == ("refused", "integrity_mismatch")
    res = await launcher.run(job(OK, iso=Isolation.runsc))
    assert (res.status, res.error_code) == ("refused", "isolation_insufficient")
    assert api.created == created  # no container was ever created


async def test_orphans_are_reaped(launcher: L.DockerSandboxLauncher) -> None:
    j = job(OK)
    assert launcher.seccomp_json is not None
    cfg = L.build_container_config(
        j, image=IMAGE, runtime="runc", seccomp_json=launcher.seccomp_json, deadline_ts=1
    )
    cid = await launcher.api.create(
        f"{L.NAME_PREFIX}{uuid.uuid4().hex[:12]}-{uuid.uuid4().hex[:6]}", cfg
    )
    try:
        assert cid in [c["Id"] for c in await launcher.api.list_labelled()]
        assert await launcher.reap_orphans() >= 1
        assert cid not in [c["Id"] for c in await launcher.api.list_labelled()]
        with pytest.raises(L.DockerRequestRefused):  # reaped: no longer ours to touch
            await launcher.api.remove(cid)
    finally:
        launcher.api.adopt(cid)
        await launcher.api.remove(cid)  # 404 is fine


# --- the container boundary alone (no supervisor, no audit hook) ------------------------------

# ruff: noqa: E501  (the probe below is a script string, kept compact)
PROBE = r"""
import ctypes, errno, json, os, socket, subprocess, sys
out = {}
def attempt(name, fn):
    try:
        r = fn(); out[name] = "OK" if r is None else r
    except OSError as e:
        out[name] = errno.errorcode.get(e.errno, str(e.errno))
    except Exception as e:
        out[name] = type(e).__name__
status = dict(l.split(":\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\t" in l)
out["uid"] = os.getuid(); out["gid"] = os.getgid(); out["groups"] = os.getgroups()
out["CapEff"] = status["CapEff"].strip(); out["CapBnd"] = status["CapBnd"].strip()
out["NoNewPrivs"] = status["NoNewPrivs"].strip(); out["Seccomp"] = status["Seccomp"].strip()
out["env"] = sorted(os.environ)
out["pid1"] = open("/proc/1/cmdline", "rb").read().split(b"\0")[0].decode()
out["pid1_env"] = sorted(k.split("=")[0] for k in open("/proc/1/environ").read().split("\0") if k)
attempt("read_shadow", lambda: open("/etc/shadow").read() and "READ")
attempt("host_paths", lambda: [p for p in ("/mnt/spasta-data", "/var/run/docker.sock",
        "/run/docker.sock", "/opt/private-ai", "/root/.docker", "/etc/docker") if os.path.exists(p)]
        + [f"/home/{n}" for n in (os.listdir("/home") if os.path.isdir("/home") else [])])
attempt("write_etc", lambda: open("/etc/evil", "w").write("x") and "WROTE")
attempt("write_usr", lambda: open("/usr/local/bin/evil", "w").write("x") and "WROTE")
attempt("write_tmp", lambda: open("/tmp/ok", "w").write("x") and None)
def exec_tmp():
    with open("/tmp/run.sh", "w") as f:
        f.write("#!/bin/sh\necho pwned\n")
    os.chmod("/tmp/run.sh", 0o755)
    return subprocess.run(["/tmp/run.sh"], capture_output=True).stdout.decode() or "RAN"
attempt("exec_tmp", exec_tmp)
def fill():
    with open("/tmp/fill", "wb") as f:
        for _ in range(64):
            f.write(b"\0" * (1 << 20)); f.flush()
    return "FILLED"
attempt("tmpfs_quota", fill)
os.remove("/tmp/fill") if os.path.exists("/tmp/fill") else None
out["interfaces"] = sorted(os.listdir("/sys/class/net"))
attempt("net_public", lambda: socket.create_connection(("1.1.1.1", 53), timeout=2) and "CONNECTED")
attempt("net_gateway", lambda: socket.create_connection((sys.argv[1], 80), timeout=2) and "CONNECTED")
attempt("dns", lambda: socket.getaddrinfo("github.com", 443) and "RESOLVED")
attempt("netlink", lambda: socket.socket(16, socket.SOCK_RAW, 0) and "OPENED")
attempt("packet", lambda: socket.socket(17, socket.SOCK_RAW, 0) and "OPENED")
attempt("memfd", lambda: os.memfd_create("x") and "CREATED")
attempt("dev_shm", lambda: os.path.exists("/dev/shm") and os.listdir("/dev/shm") is not None and "PRESENT")
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
def sc(nr, *args):
    ctypes.set_errno(0)
    r = libc.syscall(ctypes.c_long(nr), *[ctypes.c_long(a) for a in args])
    return "ALLOWED" if r >= 0 else errno.errorcode.get(ctypes.get_errno(), str(ctypes.get_errno()))
NR = {"ptrace": 101, "unshare": 272, "mount": 165, "umount2": 166, "setns": 308, "keyctl": 250,
      "add_key": 248, "request_key": 249, "bpf": 321, "userfaultfd": 323, "perf_event_open": 298,
      "io_uring_setup": 425, "kexec_load": 246, "init_module": 175, "finit_module": 313,
      "open_by_handle_at": 304, "process_vm_readv": 310, "clone3": 435, "chroot": 161,
      "pivot_root": 155, "swapon": 167, "reboot": 169}
out["syscalls"] = {
    "ptrace": sc(NR["ptrace"], 0, 0, 0, 0),  # PTRACE_TRACEME
    "unshare": sc(NR["unshare"], 0x10000000),  # CLONE_NEWUSER
    "unshare_ns": sc(NR["unshare"], 0x00020000),  # CLONE_NEWNS
    "mount": sc(NR["mount"], 0, 0, 0, 0, 0),
    "umount2": sc(NR["umount2"], 0, 0),
    "setns": sc(NR["setns"], 0, 0),
    "keyctl": sc(NR["keyctl"], 0, 0, 0, 0, 0),
    "add_key": sc(NR["add_key"], 0, 0, 0, 0, 0),
    "request_key": sc(NR["request_key"], 0, 0, 0, 0),
    "bpf": sc(NR["bpf"], 0, 0, 0),
    "userfaultfd": sc(NR["userfaultfd"], 0),
    "perf_event_open": sc(NR["perf_event_open"], 0, 0, 0, 0, 0),
    "io_uring_setup": sc(NR["io_uring_setup"], 1, 0),
    "kexec_load": sc(NR["kexec_load"], 0, 0, 0, 0),
    "init_module": sc(NR["init_module"], 0, 0, 0),
    "finit_module": sc(NR["finit_module"], 0, 0, 0),
    "open_by_handle_at": sc(NR["open_by_handle_at"], 0, 0, 0),
    "process_vm_readv": sc(NR["process_vm_readv"], 1, 0, 0, 0, 0, 0),
    "clone3": sc(NR["clone3"], 0, 0),
    "chroot": sc(NR["chroot"], 0),
    "pivot_root": sc(NR["pivot_root"], 0, 0),
    "swapon": sc(NR["swapon"], 0, 0),
    "reboot": sc(NR["reboot"], 0, 0, 0, 0),
    "personality_linux32": sc(135, 0x0008),
    "personality_query": sc(135, 0xFFFFFFFF),
}
def proc_mem():
    pid = os.fork()
    if pid == 0:
        try:
            open(f"/proc/{os.getppid()}/mem", "rb").read(1); os._exit(0)
        except OSError as e:
            os._exit(e.errno)
    return errno.errorcode.get(os.waitpid(pid, 0)[1] >> 8, "?")
attempt("parent_mem", proc_mem)
def forks():
    n = 0
    kids = []
    try:
        while n < 400:
            pid = os.fork()
            if pid == 0:
                import time; time.sleep(30); os._exit(0)
            kids.append(pid); n += 1
    except OSError:
        pass
    for k in kids:
        os.kill(k, 9); os.waitpid(k, 0)
    return n
attempt("forks", forks)
print(json.dumps(out))
"""


def _gateway() -> str:
    out = subprocess.run(
        ["docker", "network", "inspect", "bridge", "--format",
         "{{range .IPAM.Config}}{{.Gateway}}{{end}}"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return out.stdout.strip() or "172.17.0.1"


async def _probe(la: L.DockerSandboxLauncher, gateway: str) -> dict[str, Any]:
    """The hardened container config, but the probe instead of the supervisor."""
    assert la.seccomp_json is not None
    j = job(OK, pids=32, tmpfs_mb=16)
    cfg = L.build_container_config(
        j, image=IMAGE, runtime="runc", seccomp_json=la.seccomp_json,
        deadline_ts=int(time.time()) + 120,
    )  # fmt: skip
    cfg["Entrypoint"] = ["python", "-I", "-c", PROBE, gateway]
    api = la.api
    cid = await api.create(f"{L.NAME_PREFIX}{uuid.uuid4().hex[:12]}-{uuid.uuid4().hex[:6]}", cfg)
    try:
        reader, writer = await api.attach(cid)
        await api.start(cid)
        writer.write_eof()
        stdout, stderr, _ = await asyncio.wait_for(L._pump(reader, stdout_cap=1 << 20), 90)
        writer.close()
        assert stdout, stderr.decode()
        data: dict[str, Any] = json.loads(stdout)
        return data
    finally:
        await api.remove(cid)


async def test_the_container_alone_contains_a_hostile_process(
    launcher: L.DockerSandboxLauncher,
) -> None:
    gateway = _gateway()
    p = await _probe(launcher, gateway)
    print("SANDBOX_PROBE", json.dumps(p))
    assert (p["uid"], p["gid"]) == (65532, 65532) and p["groups"] in ([], [65532])
    assert p["CapEff"] == "0000000000000000" and p["CapBnd"] == "0000000000000000"
    assert p["NoNewPrivs"] == "1" and p["Seccomp"] == "2"
    assert set(p["env"]) == {"PATH", "LANG", "HOME", "HOSTNAME"}
    assert p["pid1"] == "python" and set(p["pid1_env"]) == {"PATH", "LANG", "HOME", "HOSTNAME"}
    assert p["read_shadow"] == "EACCES"
    assert p["host_paths"] == []
    assert p["write_etc"] == "EROFS" and p["write_usr"] == "EROFS" and p["write_tmp"] == "OK"
    assert p["exec_tmp"] == "EACCES"  # noexec tmpfs
    assert p["tmpfs_quota"] == "ENOSPC"
    assert p["interfaces"] == ["lo"]
    assert p["net_public"] == "ENETUNREACH" and p["net_gateway"] == "ENETUNREACH"
    assert p["dns"] != "RESOLVED"
    assert p["netlink"] == "EPERM" and p["packet"] == "EPERM"
    assert p["memfd"] == "EPERM"
    assert p["dev_shm"] != "PRESENT"
    sc = p["syscalls"]
    for name, got in sc.items():
        if name == "personality_query":
            assert got == "ALLOWED"
        elif name == "clone3":
            assert got == "ENOSYS"
        else:
            assert got == "EPERM", (name, got)
    assert p["parent_mem"] in ("EACCES", "EPERM")
    assert isinstance(p["forks"], int) and p["forks"] < 32


def test_print_measurements() -> None:
    print("SANDBOX_RUNS", json.dumps(MEASURE))
