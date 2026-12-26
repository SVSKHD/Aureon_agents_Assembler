"""Aureon sandbox supervisor: PID 1 of every sandbox container (stdlib only).

Started by the image entrypoint as ``python -I -S -B /opt/aureon/supervisor.py``. It is the
only program the sandbox image runs. One container runs exactly one job:

1. read ONE framed job from stdin (``AUREON-JOB 1 <length>\\n`` + that many bytes of JSON),
   then close stdin;
2. verify the bundle's sha256 itself (the executor and the launcher verified it too) and
   unpack the zip bundle into the size-capped tmpfs (regular files only, no absolute or
   ``..`` paths, no links, bounded count and size, no native extensions);
3. fork the plugin child: own process group, stdin ``/dev/null``, stdout/stderr into a
   bounded log pipe, every other descriptor closed but the result pipe (fd 3) and the
   violation pipe (fd 4, written only by the audit hook), hard rlimits (CPU,
   data/address space, file size, open files, no core dumps, no locked memory), cwd the
   scratch directory, ``sys.path`` = bundle + stdlib only, and an audit hook
   (``sys.addaudithook``) that refuses process creation, sockets, ctypes, gc introspection
   and file access outside the bundle/scratch/stdlib. The hook is defense in depth only: the
   security boundary is the container (namespaces, seccomp, no capabilities, read-only
   root, no network, cgroup limits), see docs/platform/phase3-notes/sandbox.md;
4. the child imports ``module:function`` from the bundle and calls ``function(input,
   config)`` (``function(input, config, secrets)`` when the job grants secrets: they are a
   plain dict argument, never environment variables) and sends the JSON object it returns
   over the result pipe;
5. the supervisor enforces the wall deadline and the output cap, then kills EVERY other
   process in the container (``kill(-1, SIGKILL)`` from PID 1 reaches setsid() escapees
   too), reaps them all, measures the children's CPU time and peak RSS with
   ``getrusage(RUSAGE_CHILDREN)`` and prints exactly one JSON result line on stdout.

Nothing here imports ``socket``, ``subprocess``, ``ctypes`` or ``ssl``: modules already
loaded by the supervisor would be inherited by the child without an ``import`` audit event,
so they must stay unloaded (tests/test_sandbox_supervisor_unit.py checks this).
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import resource
import select
import signal
import stat
import sys
import threading
import time
import zipfile

# Typing-only imports: the supervisor must not load extra modules the child would inherit
# (see above), so `typing` is never imported at run time (annotations are strings).
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, BinaryIO

PROTOCOL = 1
HEADER_RE = re.compile(rb"^AUREON-JOB 1 (\d{1,9})\n$")
MAX_JOB_BYTES = 24 * 1024 * 1024
ROOT = "/tmp/aureon"  # noqa: S108  (the container's private, size-capped tmpfs)
BUNDLE_DIR = ROOT + "/bundle"
SCRATCH_DIR = ROOT + "/scratch"
LOG_TAIL_BYTES = 4096
MAX_BUNDLE_FILES = 512
MAX_BUNDLE_UNPACKED = 16 * 1024 * 1024
MAX_VIOLATIONS = 32
RESULT_FD = 3
# Violation reports have their own pipe (SR-06c): the plugin's result traffic (forged records,
# an oversized result) can never drown or reorder them. The hook writes through builtins it
# captured at install time and checks the descriptor is still that pipe before every report;
# if the descriptor was closed, replaced or made non-blocking the child exits with
# EXIT_CHANNEL_TAMPERED, which the supervisor classifies as a policy violation.
VIOLATION_FD = 4
EXIT_CHANNEL_TAMPERED = 86
MAX_VIOLATION_BYTES = MAX_VIOLATIONS * 600
ENTRY_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,7}:[A-Za-z_][A-Za-z0-9_]*$"
)
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,99}$")
NATIVE_SUFFIXES = (".so", ".pyd", ".dylib", ".dll", ".pyc", ".pyo")
CGROUP = "/sys/fs/cgroup"

# Modules the child may never load (the import audit event fires only for modules not yet
# in sys.modules; the supervisor never loads these).
DENIED_MODULES = frozenset(
    {
        "_posixsubprocess",
        "subprocess",
        "_socket",
        "socket",
        "_ssl",
        "ssl",
        "_ctypes",
        "ctypes",
        "_posixshmem",
        "_multiprocessing",
        "pty",
        "_tkinter",
    }
)
DENIED_EVENTS = frozenset(
    {
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.spawn",
        "os.forkpty",
        "os.startfile",
        "pty.spawn",
        "subprocess.Popen",
        "_posixsubprocess.fork_exec",
        "socket.__new__",
        "socket.bind",
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.gethostname",
        "socket.getnameinfo",
        "socket.sendto",
        "socket.sethostname",
        "gc.get_objects",
        "gc.get_referrers",
        "gc.get_referents",
        "resource.setrlimit",
        "resource.prlimit",
        "os.chroot",
        "os.chdir",  # the file policy resolves relative paths against the scratch dir (SR-06)
        "os.mknod",
        "os.setxattr",
        "os.removexattr",
        "sys.addaudithook",
        "sys._current_frames",
        "sys.setprofile",
        "sys.settrace",
        "sys.monitoring.register_callback",
    }
)
DENIED_PREFIXES = ("ctypes.", "winreg.", "msvcrt.", "_winapi.", "webbrowser.")
# Path-taking events: every path argument must lie under a write-allowed root.
WRITE_EVENTS = frozenset(
    {
        "os.remove",
        "os.rename",
        "os.rmdir",
        "os.mkdir",
        "os.chmod",
        "os.chown",
        "os.link",
        "os.symlink",
        "os.truncate",
        "os.utime",
        "os.chflags",
        "os.lchflags",
        "os.lchmod",
        "os.lchown",
        "shutil.copyfile",
        "shutil.copymode",
        "shutil.copystat",
        "shutil.copytree",
        "shutil.rmtree",
        "shutil.move",
        "shutil.chown",
        "shutil.make_archive",
        "shutil.unpack_archive",
        "tempfile.mkdtemp",
        "tempfile.mkstemp",
    }
)
READ_EVENTS = frozenset({"os.listdir", "os.scandir", "glob.glob", "glob.glob/2", "os.walk"})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class SandboxPolicyError(PermissionError):
    """Raised by the audit hook. The violation is reported even if the plugin catches it."""


class JobError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.message = message[:300]


# --- job input --------------------------------------------------------------------------------


def read_job(stream: BinaryIO) -> dict[str, Any]:
    header = b""
    while not header.endswith(b"\n"):
        ch = stream.read(1)
        if not ch:
            raise JobError("bad_job", "no job header")
        header += ch
        if len(header) > 32:
            raise JobError("bad_job", "header too long")
    m = HEADER_RE.match(header)
    if m is None:
        raise JobError("bad_job", "malformed job header")
    size = int(m.group(1))
    if size > MAX_JOB_BYTES:
        raise JobError("bad_job", "job too large")
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(min(1 << 20, size - len(buf)))
        if not chunk:
            raise JobError("bad_job", "truncated job")
        buf += chunk
    try:
        job = json.loads(bytes(buf))
    except ValueError:
        raise JobError("bad_job", "job is not JSON") from None
    if not isinstance(job, dict) or job.get("protocol") != PROTOCOL:
        raise JobError("bad_job", "unsupported job protocol")
    return job


def _int(limits: dict[str, Any], key: str, lo: int, hi: int) -> int:
    v = limits.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise JobError("bad_job", f"limit {key} out of range")
    return v


def parse_job(job: dict[str, Any]) -> dict[str, Any]:
    """Validate the job and return the normalised fields (raises JobError)."""
    entry = job.get("entrypoint")
    if not isinstance(entry, str) or not ENTRY_RE.match(entry):
        raise JobError("bad_job", "bad entrypoint")
    sha = job.get("sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise JobError("bad_job", "bad sha256")
    b64 = job.get("bundle_b64")
    if not isinstance(b64, str):
        raise JobError("bad_job", "bundle missing")
    try:
        bundle = base64.b64decode(b64, validate=True)
    except ValueError:
        raise JobError("bad_job", "bundle is not base64") from None
    for key in ("input", "config"):
        if not isinstance(job.get(key, {}), dict):
            raise JobError("bad_job", f"{key} must be an object")
    secrets = job.get("secrets") or {}
    if not isinstance(secrets, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in secrets.items()
    ):
        raise JobError("bad_job", "secrets must map names to strings")
    limits = job.get("limits")
    if not isinstance(limits, dict):
        raise JobError("bad_job", "limits missing")
    return {
        "entrypoint": entry,
        "sha256": sha,
        "bundle": bundle,
        "input": job.get("input", {}),
        "config": job.get("config", {}),
        "secrets": secrets,
        "timeout_seconds": _int(limits, "timeout_seconds", 1, 900),
        "cpu_seconds": _int(limits, "cpu_seconds", 1, 900),
        "memory_bytes": _int(limits, "memory_bytes", 16 << 20, 4096 << 20),
        "max_output_bytes": _int(limits, "max_output_bytes", 1024, 8_000_000),
        "fsize_bytes": _int(limits, "fsize_bytes", 1 << 20, 1024 << 20),
        "nofile": _int(limits, "nofile", 16, 1024),
    }


# --- bundle -----------------------------------------------------------------------------------


def _safe_member(name: str) -> bool:
    if not name or len(name) > 255 or "\\" in name or "\x00" in name or name.startswith("/"):
        return False
    parts = name.rstrip("/").split("/")
    return all(NAME_RE.match(p) and p not in (".", "..") for p in parts)


def unpack_bundle(bundle: bytes, dest: str, *, max_bytes: int = MAX_BUNDLE_UNPACKED) -> int:
    """Extract a zip bundle safely. Returns the number of files. Raises JobError."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(bundle))
    except (zipfile.BadZipFile, ValueError):
        raise JobError("bundle_rejected", "bundle is not a zip archive") from None
    infos = zf.infolist()
    if len(infos) > MAX_BUNDLE_FILES:
        raise JobError("bundle_rejected", "too many files")
    seen: set[str] = set()
    total = 0
    files = 0
    os.makedirs(dest, mode=0o700, exist_ok=True)
    for info in infos:
        name = info.filename
        if not _safe_member(name):
            raise JobError("bundle_rejected", "unsafe member name")
        mode = (info.external_attr >> 16) & 0o170000
        if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise JobError("bundle_rejected", "links and special files are not allowed")
        if info.flag_bits & 0x1:
            raise JobError("bundle_rejected", "encrypted members are not allowed")
        key = name.rstrip("/")
        if key in seen:
            raise JobError("bundle_rejected", "duplicate member")
        seen.add(key)
        target = os.path.join(dest, key)
        if name.endswith("/") or mode == stat.S_IFDIR:
            os.makedirs(target, mode=0o700, exist_ok=True)
            continue
        if key.lower().endswith(NATIVE_SUFFIXES):
            raise JobError("bundle_rejected", "native or compiled code is not allowed")
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        with zf.open(info) as src, open(target, "xb") as out:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise JobError("bundle_rejected", "bundle too large when unpacked")
                out.write(chunk)
        files += 1
    # Read-only for the plugin (the audit hook also refuses chmod outside scratch).
    for root, dirs, names in os.walk(dest):
        for n in names:
            os.chmod(os.path.join(root, n), 0o400)
        for d in dirs:
            os.chmod(os.path.join(root, d), 0o500)
    os.chmod(dest, 0o500)
    return files


# --- the plugin child -------------------------------------------------------------------------


def _under(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def make_audit_hook(report, *, read_roots: tuple[str, ...], write_roots: tuple[str, ...], cwd: str):  # type: ignore[no-untyped-def]
    """The child's audit hook. `report(event, detail)` records a violation durably.

    The re-entrancy guard is per thread: a busy flag shared by all threads would let one
    thread's events pass unchecked while another thread is inside the hook."""
    busy: set[int] = set()

    def resolve(p: object) -> str | None:
        if isinstance(p, int):
            return None  # an already open descriptor
        try:
            s = os.fsdecode(p)  # type: ignore[arg-type]
        except TypeError:
            return "?"
        # the child's cwd is always `cwd`: os.chdir/os.fchdir (audit event "os.chdir") are
        # denied, so a relative path cannot be resolved elsewhere (SR-06)
        return os.path.realpath(os.path.join(cwd, s))

    def deny(event: str, detail: str) -> None:
        report(event, detail)
        raise SandboxPolicyError(f"sandbox policy: {event} is not allowed")

    def hook(event: str, args: tuple[object, ...]) -> None:
        me = threading.get_ident()
        if me in busy:
            return
        busy.add(me)
        try:
            if event in DENIED_EVENTS or event.startswith(DENIED_PREFIXES):
                deny(event, "")
            elif event == "import":
                mod = args[0] if args else ""
                top = str(mod).split(".")[0]
                if mod in DENIED_MODULES or top in DENIED_MODULES:
                    deny("import", str(mod)[:80])
            elif event == "open":
                path = resolve(args[0]) if args else "?"
                if path is None:
                    return
                mode = args[1] if len(args) > 1 else None
                flags = args[2] if len(args) > 2 else 0
                write = (isinstance(mode, str) and any(c in mode for c in "wax+")) or bool(
                    isinstance(flags, int) and flags & _WRITE_FLAGS
                )
                roots = write_roots if write else read_roots
                if not _under(path, roots):
                    deny("open", path[:120])
            elif event in WRITE_EVENTS:
                for a in args:
                    if isinstance(a, (str, bytes, os.PathLike)):
                        path = resolve(a)
                        if path is not None and not _under(path, write_roots):
                            deny(event, path[:120])
            elif event in READ_EVENTS:
                for a in args[:1]:
                    if isinstance(a, (str, bytes, os.PathLike)):
                        path = resolve(a)
                        if path is not None and not _under(path, read_roots):
                            deny(event, path[:120])
            elif event == "mmap.__new__":
                if args and isinstance(args[0], int) and args[0] != -1:
                    deny(event, "file-backed mmap")
        finally:
            busy.discard(me)

    return hook


def _send(fd: int, record: dict[str, Any]) -> None:
    data = json.dumps(record, separators=(",", ":"), default=str).encode() + b"\n"
    view = memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
        except InterruptedError:
            continue
        except OSError:
            return
        view = view[n:]


def _set_limits(spec: dict[str, Any]) -> None:
    mem = spec["memory_bytes"]
    cpu = spec["cpu_seconds"]
    for lim, value in (
        (resource.RLIMIT_CORE, (0, 0)),
        (resource.RLIMIT_CPU, (cpu, cpu + 1)),  # SIGXCPU at the soft limit, SIGKILL 1 s later
        (resource.RLIMIT_DATA, (mem, mem)),
        (resource.RLIMIT_AS, (max(2 * mem, mem + (64 << 20)),) * 2),
        (resource.RLIMIT_FSIZE, (spec["fsize_bytes"], spec["fsize_bytes"])),
        (resource.RLIMIT_NOFILE, (spec["nofile"], spec["nofile"])),
        (resource.RLIMIT_MEMLOCK, (0, 0)),
        (resource.RLIMIT_MSGQUEUE, (0, 0)),
        (resource.RLIMIT_RTPRIO, (0, 0)),
    ):
        resource.setrlimit(lim, value)
    # RLIMIT_NPROC is deliberately NOT set: without a user namespace it counts every process
    # of uid 65532 on the whole host, so one sandbox could starve another. The per-container
    # pids cgroup limit (PidsLimit) is the process-count boundary.


def violation_reporter(fd: int, limit: int = MAX_VIOLATIONS) -> Callable[[str, str], None]:
    """The hook's report function. Everything it calls is a builtin captured here (the plugin
    can rebind ``os.write`` or ``json.dumps`` in its own namespace, not these references), and
    the record is hex-framed without the json module: ``V <event-hex> <detail-hex>\n``."""
    write, fstat, exit_ = os.write, os.fstat, os._exit
    st = fstat(fd)
    ident = (st.st_dev, st.st_ino)
    if not stat.S_ISFIFO(st.st_mode):
        raise RuntimeError("violation channel is not a pipe")
    count = [0]

    def report(event: str, detail: str) -> None:
        if count[0] >= limit:
            return
        count[0] += 1
        line = b"V " + str(event)[:40].encode("utf-8", "replace").hex().encode()
        line += b" " + str(detail)[:120].encode("utf-8", "replace").hex().encode() + b"\n"
        try:
            now = fstat(fd)
            if (now.st_dev, now.st_ino) != ident:
                exit_(EXIT_CHANNEL_TAMPERED)
            view = memoryview(line)
            while view:
                n = write(fd, view)
                if n <= 0:
                    exit_(EXIT_CHANNEL_TAMPERED)
                view = view[n:]
        except InterruptedError:
            exit_(EXIT_CHANNEL_TAMPERED)
        except OSError:  # closed (EBADF), non-blocking and full (EAGAIN), reader gone (EPIPE)
            exit_(EXIT_CHANNEL_TAMPERED)

    return report


def parse_violations(buf: bytes) -> list[str]:
    out: list[str] = []
    for line in buf.split(b"\n"):
        parts = line.split(b" ")
        if len(parts) != 3 or parts[0] != b"V" or len(out) >= MAX_VIOLATIONS:
            continue
        try:
            ev = bytes.fromhex(parts[1].decode("ascii")).decode("utf-8", "replace")[:40]
            detail = bytes.fromhex(parts[2].decode("ascii")).decode("utf-8", "replace")[:120]
        except ValueError:
            continue
        out.append(f"{ev}:{detail}" if detail else (ev or "?"))
    return out


def run_child(spec: dict[str, Any], res_w: int, log_w: int, viol_w: int) -> None:
    """In the forked child. Never returns."""
    code = 70
    try:
        os.setpgid(0, 0)
        # Move the pipes clear of 0-4 first so the dup2s below cannot clobber one another.
        res_hi = fcntl.fcntl(res_w, fcntl.F_DUPFD_CLOEXEC, 64)
        viol_hi = fcntl.fcntl(viol_w, fcntl.F_DUPFD_CLOEXEC, 64)
        log_hi = fcntl.fcntl(log_w, fcntl.F_DUPFD_CLOEXEC, 64)
        devnull = os.open("/dev/null", os.O_RDONLY)
        os.dup2(devnull, 0)
        os.dup2(log_hi, 1)
        os.dup2(log_hi, 2)
        os.dup2(res_hi, RESULT_FD, inheritable=False)
        os.dup2(viol_hi, VIOLATION_FD, inheritable=False)
        os.closerange(VIOLATION_FD + 1, 65536)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGPIPE, signal.SIGXFSZ):
            signal.signal(sig, signal.SIG_DFL)
        _set_limits(spec)
        os.umask(0o077)
        os.chdir(SCRATCH_DIR)
        os.environ.clear()
        os.environ.update({"HOME": SCRATCH_DIR, "TMPDIR": SCRATCH_DIR, "LANG": "C.UTF-8"})
        sys.dont_write_bytecode = True
        stdlib = os.path.dirname(os.__file__)
        sys.path[:] = [BUNDLE_DIR] + [
            p for p in sys.path if p.startswith(sys.base_prefix) and os.path.isdir(p)
        ]
        for name in list(sys.modules):
            if name.split(".")[0] in DENIED_MODULES:
                del sys.modules[name]
        report = violation_reporter(VIOLATION_FD)
        sys.addaudithook(
            make_audit_hook(
                report,
                read_roots=(BUNDLE_DIR, SCRATCH_DIR, stdlib, "/usr/share/zoneinfo", "/dev/null"),
                write_roots=(SCRATCH_DIR, "/dev/null"),
                cwd=SCRATCH_DIR,
            )
        )
        inp, cfg, secrets = spec["input"], spec["config"], spec["secrets"]
        entry = spec["entrypoint"]
        spec.clear()  # drop the bundle and the job from the plugin's reach
        rec = _call(entry, inp, cfg, secrets)
        _send(RESULT_FD, rec)
        code = 0
    except BaseException:  # nothing may escape the child
        code = 70
    finally:
        with contextlib.suppress(BaseException):
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(code)


def _call(
    entry: str, inp: dict[str, Any], cfg: dict[str, Any], secrets: dict[str, Any]
) -> dict[str, Any]:
    import importlib

    module_name, func_name = entry.split(":")
    try:
        module = importlib.import_module(module_name)
        fn = getattr(module, func_name, None)
        if not callable(fn):
            return {"t": "result", "ok": False, "kind": "plugin", "code": "entrypoint_not_found"}
    except SandboxPolicyError:
        return {"t": "result", "ok": False, "kind": "policy", "code": "policy_violation"}
    except MemoryError:
        return {"t": "result", "ok": False, "kind": "resource", "code": "memory_limit"}
    except BaseException as exc:
        return {
            "t": "result",
            "ok": False,
            "kind": "plugin",
            "code": "entrypoint_import_failed",
            "message": type(exc).__name__,
        }
    try:
        out = fn(inp, cfg, dict(secrets)) if secrets else fn(inp, cfg)
    except SandboxPolicyError:
        return {"t": "result", "ok": False, "kind": "policy", "code": "policy_violation"}
    except MemoryError:
        return {"t": "result", "ok": False, "kind": "resource", "code": "memory_limit"}
    except BaseException as exc:  # class name only: messages can carry data
        code = getattr(exc, "code", None)
        if type(exc).__name__ == "PluginError" and isinstance(code, str) and code:
            msg = getattr(exc, "message", "")
            return {
                "t": "result",
                "ok": False,
                "kind": "plugin",
                "code": code[:64],
                "message": msg[:300] if isinstance(msg, str) else "",
            }
        return {"t": "result", "ok": False, "kind": "exception", "code": type(exc).__name__[:64]}
    if not isinstance(out, dict):
        return {"t": "result", "ok": False, "kind": "invalid_output", "code": "output_not_object"}
    try:
        json.dumps(out, allow_nan=False)
    except (TypeError, ValueError):
        return {"t": "result", "ok": False, "kind": "invalid_output", "code": "output_not_json"}
    except MemoryError:
        return {"t": "result", "ok": False, "kind": "resource", "code": "memory_limit"}
    return {"t": "result", "ok": True, "output": out}


# --- supervision ------------------------------------------------------------------------------


def _cgroup_counter(name: str, key: str) -> int | None:
    try:
        with open(f"{CGROUP}/{name}") as f:
            for line in f:
                k, _, v = line.partition(" ")
                if k == key:
                    return int(v)
    except (OSError, ValueError):
        return None
    return None


def _tmpfs_full() -> bool:
    """The size-capped /tmp is (nearly) full: the plugin ran into its disk quota."""
    try:
        st = os.statvfs(ROOT)
    except OSError:
        return False
    return st.f_bavail * st.f_frsize < 256 * 1024


def _kill_everything() -> None:
    """From PID 1 of the container's PID namespace, kill(-1) reaches every other process in
    the container (setsid() escapees included). Never outside a container: there it would
    signal every process of the user, so it is refused unless this process is PID 1."""
    if os.getpid() != 1:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(-1, signal.SIGKILL)


def _reap_all(deadline: float) -> None:
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            if time.monotonic() > deadline:
                return
            _kill_everything()
            time.sleep(0.01)


def _not_dumpable() -> None:
    """PR_SET_DUMPABLE 0 for the supervisor (SR-06): the plugin runs as the same uid, and a
    dumpable PID 1 would let it open /proc/1/fd/1 and forge the result line (or /proc/1/mem).
    Non-dumpable, /proc/1/* is owned by root and the plugin has no CAP_SYS_PTRACE. Best
    effort: without ctypes/prctl the kernel boundary (no caps, seccomp) still holds."""
    with contextlib.suppress(Exception):  # the image ships ctypes
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE, SUID_DUMP_DISABLE


def supervise(spec: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    max_out = spec["max_output_bytes"]
    # A result record wraps the output: allow the JSON envelope on top of the cap.
    pipe_cap = max_out + 4096
    oom_before = _cgroup_counter("memory.events", "oom_kill")
    pids_before = _cgroup_counter("pids.events", "max")
    res_r, res_w = os.pipe()
    log_r, log_w = os.pipe()
    viol_r, viol_w = os.pipe()
    _not_dumpable()
    try:
        pid = os.fork()
    except OSError:
        return {"status": "failed", "kind": "internal", "error_code": "fork_failed"}
    if pid == 0:
        os.close(res_r)
        os.close(log_r)
        os.close(viol_r)
        run_child(spec, res_w, log_w, viol_w)
    os.close(res_w)
    os.close(log_w)
    os.close(viol_w)
    spec["bundle"] = b""
    deadline = t0 + spec["timeout_seconds"]
    result_buf = bytearray()
    log_tail = bytearray()
    viol_buf = bytearray()
    open_fds = {res_r, log_r, viol_r}
    status_raw: int | None = None
    reason: str | None = None
    while True:
        if status_raw is None:
            try:
                wpid, st = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                wpid, st = pid, 0
            if wpid == pid:
                status_raw = st
                _kill_everything()  # descendants still holding the pipes
        if status_raw is not None and not open_fds:
            break
        now = time.monotonic()
        if now >= deadline and status_raw is None:
            reason = "wall_timeout"
            _kill_everything()
            try:
                _, status_raw = os.waitpid(pid, 0)
            except ChildProcessError:
                status_raw = 0
            break
        wait = min(0.05, max(0.0, deadline - now)) if status_raw is None else 0.2
        if not open_fds:
            time.sleep(wait)
            continue
        ready, _, _ = select.select(list(open_fds), [], [], wait)
        if not ready and status_raw is not None:
            break  # writers gone or stuck in a dying process: stop reading
        for fd in ready:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                open_fds.discard(fd)
                os.close(fd)
                continue
            if fd == res_r:
                result_buf += chunk
                if len(result_buf) > pipe_cap:
                    reason = "output_too_large"
            elif fd == viol_r:
                if len(viol_buf) < MAX_VIOLATION_BYTES:
                    viol_buf += chunk[: MAX_VIOLATION_BYTES - len(viol_buf)]
            else:
                log_tail += chunk
                if len(log_tail) > LOG_TAIL_BYTES:
                    del log_tail[: len(log_tail) - LOG_TAIL_BYTES]
        if reason == "output_too_large":
            _kill_everything()
            if status_raw is None:
                try:
                    _, status_raw = os.waitpid(pid, 0)
                except ChildProcessError:
                    status_raw = 0
            break
    _kill_everything()
    _reap_all(time.monotonic() + 3.0)
    if viol_r in open_fds:  # the loop may stop early (timeout, cap): collect what is buffered
        os.set_blocking(viol_r, False)
        with contextlib.suppress(OSError):
            while len(viol_buf) < MAX_VIOLATION_BYTES:
                chunk = os.read(viol_r, 65536)
                if not chunk:
                    break
                viol_buf += chunk[: MAX_VIOLATION_BYTES - len(viol_buf)]
    for fd in open_fds:
        try:
            os.close(fd)
        except OSError:
            pass
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_ms = int((usage.ru_utime + usage.ru_stime) * 1000)
    out: dict[str, Any] = {
        "wall_ms": int((time.monotonic() - t0) * 1000),
        "cpu_ms": cpu_ms,
        "peak_memory_bytes": int(usage.ru_maxrss) * 1024,
        "resource_source": "rusage",
        "log_tail": log_tail.decode("utf-8", "replace"),
    }
    sig = os.WTERMSIG(status_raw) if status_raw is not None and os.WIFSIGNALED(status_raw) else None
    exit_code = (
        os.WEXITSTATUS(status_raw) if status_raw is not None and os.WIFEXITED(status_raw) else None
    )
    out["exit_signal"] = sig
    out["exit_code"] = exit_code
    violations = parse_violations(bytes(viol_buf))
    if exit_code == EXIT_CHANNEL_TAMPERED and len(violations) < MAX_VIOLATIONS:
        violations.append("violation_channel:tampered")
    record: dict[str, Any] | None = None
    for line in bytes(result_buf).split(b"\n"):
        if not line.strip() or reason == "output_too_large":
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("t") == "result":
            record = rec
    out["violations"] = violations
    oom_after = _cgroup_counter("memory.events", "oom_kill")
    pids_after = _cgroup_counter("pids.events", "max")
    oom = oom_before is not None and oom_after is not None and oom_after > oom_before
    pids_hit = pids_before is not None and pids_after is not None and pids_after > pids_before
    out["limits_hit"] = [n for n, hit in (("memory", oom), ("pids", pids_hit)) if hit]

    def done(
        status: str, code: str | None = None, kind: str | None = None, **kw: object
    ) -> dict[str, Any]:
        out.update(status=status, error_code=code, kind=kind, **kw)
        return out

    if violations:  # first: a timeout or an oversized result cannot hide a violation
        return done("policy_violation", "policy_violation", "policy")
    if reason == "wall_timeout":
        return done("timed_out", "wall_timeout")
    if reason == "output_too_large":
        return done("resource_exhausted", "output_too_large")
    if sig in (signal.SIGXCPU,) or (
        sig == signal.SIGKILL and cpu_ms >= spec["cpu_seconds"] * 1000 - 50 and not oom
    ):
        return done("timed_out", "cpu_limit")
    if oom:
        return done("resource_exhausted", "memory_limit", "resource")
    if sig == signal.SIGXFSZ:
        return done("resource_exhausted", "file_size_limit", "resource")
    if record is None:
        if pids_hit:
            return done("resource_exhausted", "pids_limit", "resource")
        return done("failed", "no_result", "internal")
    if record.get("ok") is True:
        output = record.get("output")
        if not isinstance(output, dict):
            return done("failed", "output_not_object", "invalid_output")
        if len(json.dumps(output, separators=(",", ":")).encode()) > max_out:
            return done("resource_exhausted", "output_too_large", "resource")
        return done("succeeded", output=output)
    kind = str(record.get("kind", "exception"))
    code = str(record.get("code", "error"))[:64]
    msg = record.get("message")
    extra = {"error_message": msg[:300]} if isinstance(msg, str) and msg else {}
    if kind == "policy":
        return done("policy_violation", code, kind, **extra)
    if kind == "resource":
        return done("resource_exhausted", code, kind, **extra)
    if pids_hit and code in ("BlockingIOError", "OSError"):
        return done("resource_exhausted", "pids_limit", "resource")
    if code == "OSError" and _tmpfs_full():
        return done("resource_exhausted", "disk_quota", "resource")
    return done("failed", code, kind, **extra)


def emit(result: dict[str, Any]) -> None:
    """The one result line on stdout (the plugin child cannot write here: its stdout is the
    log pipe)."""
    result.setdefault("protocol", PROTOCOL)
    view = memoryview((json.dumps(result, separators=(",", ":"), default=str) + "\n").encode())
    while view:
        try:
            n = os.write(1, view)
        except InterruptedError:
            continue
        view = view[n:]


def main() -> int:
    if os.getpid() != 1:
        emit({"status": "refused", "error_code": "not_pid1", "error_message": "container only"})
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    t0 = time.monotonic()
    try:
        job = read_job(sys.stdin.buffer)
        spec = parse_job(job)
        del job
    except JobError as exc:
        emit({"status": "refused", "error_code": exc.code, "error_message": exc.message})
        return 0
    finally:
        devnull = os.open("/dev/null", os.O_RDONLY)
        os.dup2(devnull, 0)
        os.close(devnull)
    if hashlib.sha256(spec["bundle"]).hexdigest() != spec["sha256"]:
        emit({"status": "refused", "error_code": "integrity_mismatch"})
        return 0
    try:
        os.makedirs(SCRATCH_DIR, mode=0o700, exist_ok=True)
        tmpfs_free = os.statvfs(ROOT).f_bavail * os.statvfs(ROOT).f_frsize
        unpack_bundle(spec["bundle"], BUNDLE_DIR, max_bytes=min(MAX_BUNDLE_UNPACKED, tmpfs_free))
    except JobError as exc:
        emit({"status": "refused", "error_code": exc.code, "error_message": exc.message})
        return 0
    except Exception as exc:  # zipfile can raise many types on hostile input
        emit(
            {
                "status": "refused",
                "error_code": "bundle_rejected",
                "error_message": type(exc).__name__,
            }
        )
        return 0
    try:
        result = supervise(spec)
    except Exception as exc:
        _kill_everything()
        _reap_all(time.monotonic() + 3.0)
        emit({"status": "failed", "kind": "internal", "error_code": "supervisor_error",
              "error_message": type(exc).__name__})  # fmt: skip
        return 0
    result["setup_ms"] = int((time.monotonic() - t0) * 1000) - int(result.get("wall_ms") or 0)
    emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
