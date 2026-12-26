"""The sandbox launcher: the ONLY component that talks to the container engine.

`DockerSandboxLauncher` implements `SandboxRunner` (app/sandbox/protocol.py) with the Docker
Engine API over its unix socket (httpx for the JSON calls, one hand-written hijacked HTTP
request for `attach`, no Docker SDK). It runs inside the `sandbox-launcher` service (compose
profile `sandbox`, app/workers/sandbox_launcher.py) and, in tests, in-process.

For every job:

1. the bundle's sha256 is re-verified (refused `integrity_mismatch` before anything starts);
2. the isolation available now is probed (`GET /info`: runsc when SANDBOX_RUNTIME=runsc and
   the runtime is registered, else runc -> `runc_hardened`); a job whose required isolation
   is stronger is refused (`isolation_insufficient`), never downgraded;
3. the container configuration is built HERE from the job's limits (callers never pass
   container options) and `_assert_hardened` checks every invariant of
   PHASE_3_CONTRACTS.md section 3 before the create call;
4. create -> attach (stdin + stdout + stderr over one hijacked connection, so no bind
   mounts, volumes or log files are needed) -> start -> write the framed job to stdin ->
   close stdin -> read the supervisor's single JSON result line (bounded);
5. the wall deadline (job timeout + a start/stop grace) and the `cancelled` event are
   enforced from outside too: the container is killed;
6. inspect (OOMKilled, ExitCode) -> `SandboxResult`; the container is ALWAYS force-removed.

`reap_orphans` removes labelled containers whose deadline passed (a launcher that died
mid-job). Concurrency is bounded by SANDBOX_MAX_CONCURRENCY. Only `SANDBOX_IMAGE` can run.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import secrets as pysecrets
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from app.core.logging import get_logger
from app.runtime.policy import ISOLATION_RANK, Isolation
from app.sandbox.protocol import SandboxJob, SandboxResult, SandboxRunner

if TYPE_CHECKING:
    from app.core.config import Settings

log = get_logger("sandbox.launcher")

API_VERSION = "v1.47"
SANDBOX_UID = 65532
SANDBOX_USER = f"{SANDBOX_UID}:{SANDBOX_UID}"
SUPERVISOR_ENTRYPOINT = ("python", "-I", "-S", "-B", "/opt/aureon/supervisor.py")
CONTAINER_ENV = ("PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8", "HOME=/tmp")
LABEL = "aureon.sandbox"
NAME_PREFIX = "aureon-sbx-"
LABEL_KEYS = ("run_id", "step_id", "execution_id", "plugin_ref")
LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9_.@:\-]{1,100}$")
DEFAULT_SECCOMP = Path(__file__).resolve().parents[2] / "sandbox" / "seccomp.json"
START_GRACE_SECONDS = 10  # create/start/stop overhead on top of the job timeout
ENVELOPE_BYTES = 64 * 1024  # the result line around the output (+ escaped log tail)
STDERR_TAIL = 2048
NOFILE = 256
OOM_SCORE_ADJ = 800  # under host memory pressure the sandbox dies first
ISOLATION_CACHE_SECONDS = 15.0
MiB = 1024 * 1024
TMP = "/tmp"  # noqa: S108  (the container's own size-capped tmpfs, not the host's)


class SandboxConfigError(RuntimeError):
    """A container configuration violates a sandbox invariant (never created)."""


class DockerError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"docker {status}: {message[:200]}")
        self.status = status


@dataclass(frozen=True, slots=True)
class LauncherConfig:
    image: str
    docker_socket: str = "/var/run/docker.sock"
    runtime: str = "runsc"  # preferred runtime: runsc (gVisor) or runc
    max_concurrency: int = 2
    seccomp_path: Path = DEFAULT_SECCOMP
    api_version: str = API_VERSION

    @classmethod
    def from_settings(cls, settings: Settings, **overrides: Any) -> LauncherConfig:
        values: dict[str, Any] = {
            "image": settings.SANDBOX_IMAGE,
            "docker_socket": settings.SANDBOX_DOCKER_SOCKET,
            "runtime": settings.SANDBOX_RUNTIME,
            "max_concurrency": settings.SANDBOX_MAX_CONCURRENCY,
        }
        values.update(overrides)
        return cls(**values)


def load_seccomp(path: Path) -> str:
    """The profile as the compact JSON string Docker expects inline in SecurityOpt."""
    profile = json.loads(path.read_text())
    if profile.get("defaultAction") != "SCMP_ACT_ERRNO" or not profile.get("syscalls"):
        raise SandboxConfigError("seccomp profile must default to SCMP_ACT_ERRNO")
    return json.dumps(profile, separators=(",", ":"), sort_keys=True)


def seccomp_digest(seccomp_json: str) -> str:
    return hashlib.sha256(seccomp_json.encode()).hexdigest()


# --- configuration (pure) ---------------------------------------------------------------------


def _labels(job: SandboxJob, deadline_ts: int) -> dict[str, str]:
    labels = {LABEL: "1", "aureon.job_id": str(job.job_id), "aureon.deadline": str(deadline_ts)}
    for key in LABEL_KEYS:
        value = job.labels.get(key)
        if value and LABEL_VALUE_RE.match(value):
            labels[f"aureon.{key}"] = value
    return labels


def build_container_config(
    job: SandboxJob, *, image: str, runtime: str, seccomp_json: str, deadline_ts: int
) -> dict[str, Any]:
    """The full Docker create body for `job`. Only the job's LIMITS influence it."""
    lim = job.limits
    memory = lim.memory_mb * MiB
    return {
        "Image": image,
        "Entrypoint": list(SUPERVISOR_ENTRYPOINT),
        "Cmd": [],
        "User": SANDBOX_USER,
        "WorkingDir": TMP,
        "Env": list(CONTAINER_ENV),
        "Hostname": "sandbox",
        "AttachStdin": True,
        "AttachStdout": True,
        "AttachStderr": True,
        "OpenStdin": True,
        "StdinOnce": True,
        "Tty": False,
        "NetworkDisabled": True,
        "StopSignal": "SIGKILL",
        "Labels": _labels(job, deadline_ts),
        "HostConfig": {
            "Runtime": runtime,
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "CapAdd": [],
            "SecurityOpt": ["no-new-privileges:true", f"seccomp={seccomp_json}"],
            "PidsLimit": lim.pids,
            "Memory": memory,
            "MemorySwap": memory,
            "MemoryReservation": 0,
            "OomKillDisable": False,
            "OomScoreAdj": OOM_SCORE_ADJ,
            "NanoCpus": round(lim.cpus * 1e9),
            "Tmpfs": {TMP: f"rw,noexec,nosuid,nodev,size={lim.tmpfs_mb}m,mode=1777"},
            "IpcMode": "none",  # private IPC namespace, no /dev/shm
            "PidMode": "",
            "UTSMode": "",
            "UsernsMode": "",
            "CgroupnsMode": "private",
            "Binds": [],
            "Mounts": [],
            "Devices": [],
            "DeviceRequests": [],
            "VolumesFrom": [],
            "PortBindings": {},
            "PublishAllPorts": False,
            "ExtraHosts": [],
            "Dns": [],
            "Sysctls": {},
            "GroupAdd": [],
            "Ulimits": [
                {"Name": "nofile", "Soft": NOFILE, "Hard": NOFILE},
                {"Name": "core", "Soft": 0, "Hard": 0},
            ],
            "LogConfig": {"Type": "none", "Config": {}},
            "RestartPolicy": {"Name": "no"},
            "AutoRemove": False,  # removed by the launcher after inspect
            "Init": False,  # the supervisor is PID 1
        },
    }


def _assert_hardened(cfg: dict[str, Any], *, image: str, seccomp_json: str) -> None:
    """Every container invariant (PHASE_3_CONTRACTS.md section 3), checked before create."""
    p: list[str] = []
    hc = cfg.get("HostConfig") or {}
    if not image or cfg.get("Image") != image:
        p.append("image must be SANDBOX_IMAGE")
    if tuple(cfg.get("Entrypoint") or ()) != SUPERVISOR_ENTRYPOINT or cfg.get("Cmd"):
        p.append("entrypoint must be the supervisor")
    if cfg.get("User") != SANDBOX_USER:
        p.append("user must be 65532:65532")
    if hc.get("NetworkMode") != "none" or cfg.get("NetworkDisabled") is not True:
        p.append("network must be none")
    if hc.get("ReadonlyRootfs") is not True:
        p.append("root filesystem must be read-only")
    if hc.get("Privileged"):
        p.append("privileged is forbidden")
    if hc.get("CapDrop") != ["ALL"] or hc.get("CapAdd"):
        p.append("all capabilities must be dropped")
    sec = hc.get("SecurityOpt") or []
    if "no-new-privileges:true" not in sec:
        p.append("no-new-privileges is required")
    if f"seccomp={seccomp_json}" not in sec or any(
        s.startswith(("seccomp=unconfined", "apparmor=unconfined", "label=disable")) for s in sec
    ):
        p.append("the custom seccomp profile is required")
    if not isinstance(hc.get("PidsLimit"), int) or not 1 <= hc["PidsLimit"] <= 512:
        p.append("pids limit required")
    mem = hc.get("Memory")
    if not isinstance(mem, int) or mem <= 0 or hc.get("MemorySwap") != mem:
        p.append("memory limit required and memory-swap must equal it")
    if not isinstance(hc.get("NanoCpus"), int) or hc["NanoCpus"] <= 0:
        p.append("cpu limit required")
    tmpfs = hc.get("Tmpfs") or {}
    opts = set(str(tmpfs.get(TMP, "")).split(","))
    if set(tmpfs) != {TMP} or not {"noexec", "nosuid", "nodev"} <= opts:
        p.append("tmpfs /tmp must be the only tmpfs, noexec,nosuid,nodev")
    if not any(o.startswith("size=") for o in opts):
        p.append("tmpfs must be size-capped")
    for key in ("Binds", "Mounts", "Devices", "DeviceRequests", "VolumesFrom", "GroupAdd"):
        if hc.get(key):
            p.append(f"{key} must be empty")
    if cfg.get("Volumes"):
        p.append("volumes must be empty")
    if hc.get("PortBindings") or hc.get("PublishAllPorts"):
        p.append("no ports")
    for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode"):
        if hc.get(key) in ("host",) or str(hc.get(key, "")).startswith("container:"):
            p.append(f"{key} must not share a namespace")
    if hc.get("CgroupnsMode") != "private":
        p.append("private cgroup namespace required")
    if hc.get("Sysctls"):
        p.append("no sysctls")
    if (hc.get("LogConfig") or {}).get("Type") != "none":
        p.append("LogConfig must be none")
    env = cfg.get("Env") or []
    if sorted(env) != sorted(CONTAINER_ENV):
        p.append("environment must be the fixed minimal set (no secrets)")
    if (cfg.get("Labels") or {}).get(LABEL) != "1":
        p.append("the aureon.sandbox label is required")
    if hc.get("Runtime") not in ("runc", "runsc"):
        p.append("runtime must be runc or runsc")
    if p:
        raise SandboxConfigError("; ".join(p))


def job_frame(job: SandboxJob, *, memory_bytes: int, nofile: int = 64) -> bytes:
    """The supervisor's stdin frame (app/sandbox/supervisor.py read_job)."""
    lim = job.limits
    payload = {
        "protocol": 1,
        "sha256": job.artifact_sha256,
        "bundle_b64": base64.b64encode(job.bundle).decode(),
        "entrypoint": job.entrypoint,
        "input": job.input,
        "config": job.config,
        "secrets": {k: v.get_secret_value() for k, v in job.secrets.items()},
        "limits": {
            "timeout_seconds": lim.timeout_seconds,
            "cpu_seconds": lim.cpu_seconds,
            "memory_bytes": memory_bytes,
            "max_output_bytes": lim.max_output_bytes,
            "fsize_bytes": max(MiB, lim.tmpfs_mb * MiB),
            "nofile": nofile,
        },
    }
    data = json.dumps(payload, separators=(",", ":")).encode()
    return b"AUREON-JOB 1 %d\n" % len(data) + data


def parse_supervisor_line(stdout: bytes) -> dict[str, Any] | None:
    for line in reversed(stdout.split(b"\n")):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return None
        return rec if isinstance(rec, dict) and rec.get("protocol") == 1 else None
    return None


_STATUSES = {
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
    "resource_exhausted",
    "policy_violation",
    "refused",
}
_KINDS = {"plugin", "exception", "invalid_output", "internal"}


def _safe_text(text: str, limit: int) -> str:
    from app.plugins.redact import redact_text

    return redact_text(text[-limit:], "preview")[-limit:]


def result_from_supervisor(
    sup: dict[str, Any] | None,
    *,
    isolation: Isolation,
    sandbox_id: str,
    exit_code: int | None,
    oom_killed: bool,
    killed: str | None,
    overflow: bool,
    wall_ms: int,
    stderr: bytes,
    timings: dict[str, int],
) -> SandboxResult:
    """Combine the supervisor's report with what the launcher saw from outside."""
    base: dict[str, Any] = {
        "isolation": isolation,
        "sandbox_id": sandbox_id,
        "exit_code": exit_code,
        "oom_killed": oom_killed,
        "wall_ms": wall_ms,
        "timings": timings,
    }
    tail = ""
    if sup is not None:
        tail = str(sup.get("log_tail") or "")
        if isinstance(sup.get("cpu_ms"), int):
            base["cpu_ms"] = sup["cpu_ms"]
            base["resource_source"] = "rusage"
        if isinstance(sup.get("peak_memory_bytes"), int):
            base["peak_memory_bytes"] = sup["peak_memory_bytes"]
            base["resource_source"] = "rusage"
        base["violations"] = [str(v)[:200] for v in (sup.get("violations") or [])][:32]
    tail = (tail + stderr.decode("utf-8", "replace"))[-STDERR_TAIL:]
    base["stderr_tail"] = _safe_text(tail, STDERR_TAIL) if tail else ""

    def res(status: str, code: str | None, **kw: Any) -> SandboxResult:
        return SandboxResult(status=status, error_code=code, **base, **kw)

    if killed == "cancelled":
        return res("cancelled", "cancelled")
    if killed == "timeout":
        return res("timed_out", "wall_timeout")
    if overflow:
        return res("resource_exhausted", "output_too_large")
    if sup is None:
        if oom_killed:
            return res("resource_exhausted", "memory_limit")
        return res("failed", "supervisor_error", failure_kind="internal")
    status = str(sup.get("status"))
    if status not in _STATUSES:
        return res("failed", "supervisor_error", failure_kind="internal")
    if oom_killed and status != "succeeded":
        return res("resource_exhausted", "memory_limit")
    code = sup.get("error_code")
    code = str(code)[:64] if code else None
    msg = sup.get("error_message")
    extra: dict[str, Any] = {}
    if isinstance(msg, str) and msg:
        extra["error_message"] = _safe_text(msg, 300)
    kind = sup.get("kind")
    if status == "failed":
        extra["failure_kind"] = kind if kind in _KINDS else "internal"
    if status == "succeeded":
        output = sup.get("output")
        if not isinstance(output, dict):
            return res("failed", "output_not_object", failure_kind="invalid_output")
        extra["output"] = output
    if status == "refused":
        # The supervisor refused before forking the plugin (bad job, bundle, integrity).
        extra["isolation"] = isolation
    return res(status, code, **extra)


# --- the Docker Engine API --------------------------------------------------------------------


_CID = r"[0-9a-f]{64}"
CID_RE = re.compile(rf"^{_CID}$")
CONTAINER_NAME_RE = re.compile(rf"^{re.escape(NAME_PREFIX)}[0-9a-f]{{12}}-[0-9a-f]{{6}}$")
# The ONLY Engine API requests the launcher may send (SR-09). Anything else (exec, build,
# images/create, volumes, networks, swarm, plugins, commit, archive, update, ...) is refused
# before a byte reaches the socket, whatever code path asks for it.
ALLOWED_REQUESTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/info$")),
    ("GET", re.compile(r"^/images/[^/]+/json$")),
    ("POST", re.compile(r"^/containers/create$")),
    ("POST", re.compile(rf"^/containers/{_CID}/(start|kill|wait|attach)$")),
    ("GET", re.compile(rf"^/containers/{_CID}/json$")),
    ("DELETE", re.compile(rf"^/containers/{_CID}$")),
    ("GET", re.compile(r"^/containers/json$")),
)
# Create-body invariants checked again at the transport, independently of _assert_hardened.
_HOST_PINNED: dict[str, Any] = {
    "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "CapAdd": [],
    "CapDrop": ["ALL"], "IpcMode": "none", "PidMode": "", "UTSMode": "", "UsernsMode": "",
    "CgroupnsMode": "private", "Binds": [], "Mounts": [], "Devices": [], "DeviceRequests": [],
    "VolumesFrom": [], "PortBindings": {}, "PublishAllPorts": False, "ExtraHosts": [],
    "Dns": [], "Sysctls": {}, "GroupAdd": [], "RestartPolicy": {"Name": "no"},
}  # fmt: skip
_HOST_KEYS = frozenset(_HOST_PINNED) | {
    "Runtime", "SecurityOpt", "PidsLimit", "Memory", "MemorySwap", "MemoryReservation",
    "OomKillDisable", "OomScoreAdj", "NanoCpus", "Tmpfs", "Ulimits", "LogConfig", "AutoRemove",
    "Init",
}  # fmt: skip
_TOP_KEYS = frozenset(
    {
        "Image", "Entrypoint", "Cmd", "User", "WorkingDir", "Env", "Hostname", "AttachStdin",
        "AttachStdout", "AttachStderr", "OpenStdin", "StdinOnce", "Tty", "NetworkDisabled",
        "StopSignal", "Labels", "HostConfig",
    }
)  # fmt: skip


class DockerRequestRefused(DockerError):
    """A request outside the launcher's allowlist; never sent."""

    def __init__(self, message: str) -> None:
        super().__init__(0, f"refused by the launcher allowlist: {message}")
        log.error("sandbox_docker_request_refused", reason=message[:120])


def guard_create_body(config: dict[str, Any], *, allowed_image: str | None) -> None:
    problems: list[str] = []
    if set(config) - _TOP_KEYS:
        problems.append(f"top-level keys {sorted(set(config) - _TOP_KEYS)}")
    if allowed_image is not None and config.get("Image") != allowed_image:
        problems.append("image")
    if config.get("NetworkDisabled") is not True:
        problems.append("NetworkDisabled")
    user = str(config.get("User", ""))
    if user in ("", "0", "root") or user.startswith(("0:", "root:")):
        problems.append("User")
    hc = config.get("HostConfig")
    if not isinstance(hc, dict):
        problems.append("HostConfig")
        hc = {}
    if set(hc) - _HOST_KEYS:
        problems.append(f"host keys {sorted(set(hc) - _HOST_KEYS)}")
    for k, v in _HOST_PINNED.items():
        if hc.get(k) != v:
            problems.append(k)
    if hc.get("Runtime") not in ("runc", "runsc"):
        problems.append("Runtime")
    opts = hc.get("SecurityOpt") or []
    if "no-new-privileges:true" not in opts or not any(
        isinstance(o, str) and o.startswith("seccomp=") and o != "seccomp=unconfined" for o in opts
    ):
        problems.append("SecurityOpt")
    if any(
        isinstance(o, str) and ("unconfined" in o or o.startswith("label=disable")) for o in opts
    ):
        problems.append("SecurityOpt unconfined")
    if problems:
        raise DockerRequestRefused("create body refused: " + ", ".join(problems))


class DockerAPI:
    """The handful of Engine API calls the launcher needs, over the unix socket.

    Attack-surface reduction (SR-09): every request passes `_guard` (method + path allowlist,
    container ids must be full hex ids this instance created or explicitly adopted after the
    reaper's label/name/image check, create names must carry the sandbox prefix, container
    listing must filter on the sandbox label, image lookups only for the configured image) and
    the create body is checked again by `guard_create_body`."""

    def __init__(
        self, socket_path: str, api_version: str = API_VERSION, *, allowed_image: str | None = None
    ) -> None:
        self.socket_path = socket_path
        self.api_version = api_version
        self.allowed_image = allowed_image
        self._owned: set[str] = set()
        self._client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket_path),
            base_url=f"http://docker/{api_version}",
            timeout=httpx.Timeout(30.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def adopt(self, cid: str) -> None:
        """Let the orphan reaper act on a container it identified as ours (label, name prefix
        and image all checked by the caller)."""
        if not CID_RE.match(cid):
            raise DockerRequestRefused("container id")
        self._owned.add(cid)

    def _guard(self, method: str, path: str, params: dict[str, Any] | None = None) -> None:
        if not any(m == method and rx.match(path) for m, rx in ALLOWED_REQUESTS):
            raise DockerRequestRefused(f"{method} {path.split('?')[0][:80]}")
        parts = path.split("/")
        if len(parts) >= 3 and parts[1] == "containers" and CID_RE.match(parts[2]):
            if parts[2] not in self._owned:
                raise DockerRequestRefused("container not created by this launcher")
        if path == "/containers/create":
            name = str((params or {}).get("name", ""))
            if not CONTAINER_NAME_RE.match(name):
                raise DockerRequestRefused("container name")
        if path == "/containers/json":
            filters = str((params or {}).get("filters", ""))
            if f'"{LABEL}=1"' not in filters:
                raise DockerRequestRefused("container listing must filter on the sandbox label")
        if path.startswith("/images/") and self.allowed_image is not None:
            if path != f"/images/{quote(self.allowed_image, safe='')}/json":
                raise DockerRequestRefused("image")

    async def _call(
        self, method: str, path: str, *, ok: tuple[int, ...] = (200,), **kw: Any
    ) -> httpx.Response:
        self._guard(method, path, kw.get("params"))
        r = await self._client.request(method, path, **kw)
        if r.status_code not in ok:
            raise DockerError(r.status_code, r.text)
        return r

    async def info(self) -> dict[str, Any]:
        data: dict[str, Any] = (await self._call("GET", "/info")).json()
        return data

    async def image(self, name: str) -> dict[str, Any] | None:
        path = f"/images/{quote(name, safe='')}/json"
        self._guard("GET", path)
        r = await self._client.get(path)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise DockerError(r.status_code, r.text)
        data: dict[str, Any] = r.json()
        return data

    async def create(self, name: str, config: dict[str, Any]) -> str:
        guard_create_body(config, allowed_image=self.allowed_image)
        r = await self._call("POST", "/containers/create", ok=(201,), params={"name": name},
                             json=config)  # fmt: skip
        cid: str = r.json()["Id"]
        if not CID_RE.match(cid):
            raise DockerError(0, "unexpected container id")
        self._owned.add(cid)
        return cid

    async def start(self, cid: str) -> None:
        await self._call("POST", f"/containers/{cid}/start", ok=(204, 304))

    async def kill(self, cid: str) -> None:
        with contextlib.suppress(DockerError, httpx.HTTPError):
            await self._call("POST", f"/containers/{cid}/kill", ok=(204, 404, 409))

    async def wait(self, cid: str, max_wait: float) -> int | None:
        try:
            r = await self._call(
                "POST", f"/containers/{cid}/wait", params={"condition": "not-running"},
                timeout=max_wait,
            )  # fmt: skip
        except (DockerError, httpx.HTTPError):
            return None
        code = r.json().get("StatusCode")
        return int(code) if isinstance(code, int) else None

    async def inspect(self, cid: str) -> dict[str, Any]:
        data: dict[str, Any] = (await self._call("GET", f"/containers/{cid}/json")).json()
        return data

    async def remove(self, cid: str) -> None:
        await self._call("DELETE", f"/containers/{cid}", ok=(204, 404),
                         params={"force": "true", "v": "true"})  # fmt: skip
        self._owned.discard(cid)

    async def list_labelled(self) -> list[dict[str, Any]]:
        filters = json.dumps({"label": [f"{LABEL}=1"]})
        r = await self._call("GET", "/containers/json", params={"all": "true", "filters": filters})
        data: list[dict[str, Any]] = r.json()
        return data

    async def attach(self, cid: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Hijacked `attach` (stdin + stdout + stderr). httpx cannot half-close a hijacked
        connection, which is how stdin EOF reaches the container, so this one request is
        written by hand."""
        self._guard("POST", f"/containers/{cid}/attach")
        reader, writer = await asyncio.open_unix_connection(self.socket_path, limit=1 << 20)
        req = (
            f"POST /{self.api_version}/containers/{cid}/attach"
            "?stream=1&stdin=1&stdout=1&stderr=1 HTTP/1.1\r\n"
            "Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: 0\r\n\r\n"
        )
        writer.write(req.encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        status = head.split(b"\r\n", 1)[0]
        if not (status.startswith(b"HTTP/1.1 101") or status.startswith(b"HTTP/1.1 200")):
            writer.close()
            raise DockerError(0, f"attach refused: {status[:80]!r}")
        return reader, writer


async def _pump(reader: asyncio.StreamReader, *, stdout_cap: int) -> tuple[bytes, bytes, bool]:
    """Read the multiplexed attach stream until EOF. Returns (stdout, stderr tail, overflow)."""
    out = bytearray()
    err = bytearray()
    while True:
        try:
            header = await reader.readexactly(8)
        except asyncio.IncompleteReadError:
            break
        kind, size = header[0], int.from_bytes(header[4:8], "big")
        try:
            payload = await reader.readexactly(size)
        except asyncio.IncompleteReadError as exc:
            payload = exc.partial
        if kind == 1:
            out += payload
            if len(out) > stdout_cap:
                return bytes(out[:stdout_cap]), bytes(err), True
        elif kind == 2:
            err += payload
            if len(err) > STDERR_TAIL:
                del err[: len(err) - STDERR_TAIL]
        if len(payload) < size:
            break
    return bytes(out), bytes(err), False


# --- the launcher -----------------------------------------------------------------------------


class DockerSandboxLauncher(SandboxRunner):
    def __init__(self, config: LauncherConfig, *, api: DockerAPI | None = None) -> None:
        self.config = config
        self.api = api or DockerAPI(
            config.docker_socket, config.api_version, allowed_image=config.image or None
        )
        self._sem = asyncio.Semaphore(config.max_concurrency)
        self._active: dict[str, uuid.UUID] = {}
        self._iso_cache: tuple[float, Isolation | None] | None = None
        self.last_probe_problem: str | None = None
        try:
            self.seccomp_json: str | None = load_seccomp(config.seccomp_path)
        except (OSError, ValueError, SandboxConfigError) as exc:
            self.seccomp_json = None
            log.error("sandbox_seccomp_unavailable", error=type(exc).__name__)

    @classmethod
    def from_settings(cls, settings: Settings, **overrides: Any) -> DockerSandboxLauncher:
        return cls(LauncherConfig.from_settings(settings, **overrides))

    async def aclose(self) -> None:
        await self.api.aclose()

    @property
    def active(self) -> int:
        return len(self._active)

    # -- isolation ---------------------------------------------------------------------------

    async def available_isolation(self) -> Isolation | None:
        now = time.monotonic()
        if self._iso_cache and now - self._iso_cache[0] < ISOLATION_CACHE_SECONDS:
            return self._iso_cache[1]
        iso = await self._probe()
        self._iso_cache = (now, iso)
        return iso

    async def _probe(self) -> Isolation | None:
        def no(problem: str) -> Isolation | None:
            """Record why no isolation is available; returns the probe's "none" result."""
            self.last_probe_problem = problem
            return None

        if not self.config.image:
            return no("image_not_configured")
        if self.seccomp_json is None:
            return no("seccomp_profile_unavailable")
        try:
            info = await self.api.info()
            image = await self.api.image(self.config.image)
        except (DockerError, httpx.HTTPError, OSError) as exc:
            return no(f"engine_unreachable:{type(exc).__name__}")
        if image is None:
            return no("image_missing")
        if not any("name=seccomp" in s for s in info.get("SecurityOptions") or []):
            return no("seccomp_unsupported")
        runtimes = set((info.get("Runtimes") or {}).keys())
        self.last_probe_problem = None
        if self.config.runtime == "runsc" and "runsc" in runtimes:
            return Isolation.runsc
        if "runc" in runtimes or info.get("DefaultRuntime") == "runc":
            return Isolation.runc_hardened
        return no("no_supported_runtime")

    # -- run ---------------------------------------------------------------------------------

    def _refused(self, code: str, message: str = "") -> SandboxResult:
        return SandboxResult(status="refused", error_code=code, error_message=message or None)

    async def run(
        self, job: SandboxJob, *, cancelled: asyncio.Event | None = None
    ) -> SandboxResult:
        if hashlib.sha256(job.bundle).hexdigest() != job.artifact_sha256:
            return self._refused("integrity_mismatch", "bundle sha256 does not match")
        if self.seccomp_json is None:
            return self._refused("isolation_unavailable", "seccomp profile unavailable")
        iso = await self.available_isolation()
        if iso is None:
            return self._refused("isolation_unavailable", self.last_probe_problem or "")
        if ISOLATION_RANK[iso] < ISOLATION_RANK[job.isolation_required]:
            return self._refused(
                "isolation_insufficient",
                f"{job.isolation_required.value} required, {iso.value} available",
            )
        if cancelled is not None and cancelled.is_set():
            return SandboxResult(status="cancelled", error_code="cancelled")
        t_wait = time.monotonic()
        while True:
            try:
                await asyncio.wait_for(self._sem.acquire(), 0.25)
                break
            except TimeoutError:
                if cancelled is not None and cancelled.is_set():
                    return SandboxResult(status="cancelled", error_code="cancelled")
        try:
            queue_ms = int((time.monotonic() - t_wait) * 1000)
            return await self._run_container(job, iso, cancelled, queue_ms=queue_ms)
        finally:
            self._sem.release()

    async def _run_container(
        self, job: SandboxJob, iso: Isolation, cancelled: asyncio.Event | None, *, queue_ms: int
    ) -> SandboxResult:
        assert self.seccomp_json is not None
        runtime = "runsc" if iso is Isolation.runsc else "runc"
        lim = job.limits
        outer = lim.timeout_seconds + START_GRACE_SECONDS
        deadline_ts = int(time.time()) + outer + 5
        cfg = build_container_config(
            job, image=self.config.image, runtime=runtime, seccomp_json=self.seccomp_json,
            deadline_ts=deadline_ts,
        )  # fmt: skip
        try:
            _assert_hardened(cfg, image=self.config.image, seccomp_json=self.seccomp_json)
        except SandboxConfigError as exc:
            log.error("sandbox_config_refused", job_id=str(job.job_id), problems=str(exc))
            return self._refused("launcher_refused", "container configuration not hardened")
        name = f"{NAME_PREFIX}{job.job_id.hex[:12]}-{pysecrets.token_hex(3)}"
        frame = job_frame(job, memory_bytes=lim.memory_mb * MiB)
        timings: dict[str, int] = {"queue_ms": queue_ms}
        cid: str | None = None
        t0 = time.monotonic()
        try:
            try:
                cid = await self.api.create(name, cfg)
            except (DockerError, httpx.HTTPError, OSError) as exc:
                log.error("sandbox_create_failed", job_id=str(job.job_id), error=str(exc)[:200])
                return self._refused("launcher_refused", "container create failed")
            self._active[cid] = job.job_id
            timings["create_ms"] = int((time.monotonic() - t0) * 1000)
            return await self._attach_and_run(
                job, cid, frame, iso, cancelled, outer=outer, timings=timings, t0=t0
            )
        finally:
            if cid is not None:
                t_rm = time.monotonic()
                try:
                    await asyncio.shield(self.api.remove(cid))
                except (DockerError, httpx.HTTPError, OSError) as exc:
                    log.error("sandbox_remove_failed", container=cid[:12], error=str(exc)[:200])
                timings["remove_ms"] = int((time.monotonic() - t_rm) * 1000)
                self._active.pop(cid, None)

    async def _attach_and_run(
        self,
        job: SandboxJob,
        cid: str,
        frame: bytes,
        iso: Isolation,
        cancelled: asyncio.Event | None,
        *,
        outer: int,
        timings: dict[str, int],
        t0: float,
    ) -> SandboxResult:
        lim = job.limits
        killed: str | None = None
        overflow = False
        stdout = b""
        stderr = b""
        reader, writer = await self.api.attach(cid)
        t_start = time.monotonic()
        try:
            await self.api.start(cid)
            timings["start_ms"] = int((time.monotonic() - t_start) * 1000)
            pump = asyncio.create_task(
                _pump(reader, stdout_cap=lim.max_output_bytes + ENVELOPE_BYTES)
            )
            try:
                writer.write(frame)
                await writer.drain()
                if writer.can_write_eof():
                    writer.write_eof()
            except (ConnectionError, OSError):
                pass  # the container already exited; its result (or absence) decides
            waiters: set[asyncio.Future[Any]] = {pump}
            cancel_task = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None
            if cancel_task is not None:
                waiters.add(cancel_task)
            try:
                done, _ = await asyncio.wait(
                    waiters, timeout=outer, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()
            if pump in done:
                stdout, stderr, overflow = pump.result()
                if overflow:
                    await self.api.kill(cid)
            else:
                killed = (
                    "cancelled" if cancel_task is not None and cancel_task in done else "timeout"
                )
                await self.api.kill(cid)
                with contextlib.suppress(Exception):
                    stdout, stderr, overflow = await asyncio.wait_for(pump, 5)
                if not pump.done():
                    pump.cancel()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        exit_code = await self.api.wait(cid, max_wait=15)
        timings["run_ms"] = int((time.monotonic() - t_start) * 1000)
        oom = False
        try:
            state = (await self.api.inspect(cid)).get("State") or {}
            oom = bool(state.get("OOMKilled"))
            if exit_code is None and isinstance(state.get("ExitCode"), int):
                exit_code = state["ExitCode"]
        except (DockerError, httpx.HTTPError):
            pass
        sup = None if (killed or overflow) else parse_supervisor_line(stdout)
        result = result_from_supervisor(
            sup, isolation=iso, sandbox_id=cid[:12], exit_code=exit_code, oom_killed=oom,
            killed=killed, overflow=overflow, wall_ms=int((time.monotonic() - t0) * 1000),
            stderr=stderr, timings=timings,
        )  # fmt: skip
        log.info(
            "sandbox_finished",
            job_id=str(job.job_id),
            container=cid[:12],
            status=result.status,
            error_code=result.error_code,
            isolation=iso.value,
            **timings,
        )
        return result

    # -- orphans -----------------------------------------------------------------------------

    async def reap_orphans(self, max_age_seconds: int = 900 + START_GRACE_SECONDS + 60) -> int:
        """Remove sandbox containers (label + name prefix + our image) past their deadline or
        older than `max_age_seconds` that this launcher is not running. Never touches any
        other container."""
        try:
            rows = await self.api.list_labelled()
        except (DockerError, httpx.HTTPError, OSError):
            return 0
        now = time.time()
        removed = 0
        for row in rows:
            cid = str(row.get("Id", ""))
            labels = row.get("Labels") or {}
            names = row.get("Names") or []
            if (
                not cid
                or cid in self._active
                or labels.get(LABEL) != "1"
                or not any(str(n).lstrip("/").startswith(NAME_PREFIX) for n in names)
                or row.get("Image") != self.config.image
            ):
                continue
            try:
                deadline = int(labels.get("aureon.deadline", "0"))
            except ValueError:
                deadline = 0
            created = float(row.get("Created") or 0)
            if now > deadline or now - created > max_age_seconds:
                with contextlib.suppress(DockerError, httpx.HTTPError, OSError):
                    self.api.adopt(cid)
                    await self.api.remove(cid)
                    removed += 1
                    log.warning("sandbox_orphan_reaped", container=cid[:12])
        return removed


__all__ = [
    "DockerAPI",
    "DockerRequestRefused",
    "DockerSandboxLauncher",
    "LauncherConfig",
    "SandboxConfigError",
    "build_container_config",
    "guard_create_body",
    "job_frame",
    "load_seccomp",
    "parse_supervisor_line",
    "result_from_supervisor",
]
