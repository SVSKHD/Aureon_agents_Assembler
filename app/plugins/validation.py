"""Plugin bundles, imports and the validation pipeline (Phase 3, docs/platform/
07-security-sandbox.md section 5; PHASE_3_CONTRACTS.md sections 2-4).

A *sandbox bundle* is the complete, content-addressed definition of an imported or generated
plugin: its manifest, its source files (helper modules included) and its dependency
lockfile. The platform never imports or executes it: only the sandbox supervisor loads it,
inside the sandbox container. Format (`aureon.bundle.v1`): the deterministic zip archive the
supervisor unpacks (app/sandbox/supervisor.py `unpack_bundle`; stored, sorted members, fixed
timestamps and modes):

    plugin.py, helpers/x.py, ...   # the source files (relative POSIX paths, UTF-8 text)
    aureon_bundle.json             # {"format": "aureon.bundle.v1", "manifest": {...}}
    requirements.lock              # "name==1.2.3 --hash=sha256:..." lines (when any)

`artifact_sha256 = sha256(zip bytes)`: one checksum covers every bundle file, the manifest
(entrypoint and declared execution fields included) and the lockfile. The sandbox executor
re-verifies it before every run, and the version's `source_ref` is the manifest entrypoint.

The validation pipeline produces `test_evidence` (stored on the version; results, not code):

1. `schema`: the manifest and the stored row agree; schemas are closed objects; declared
   fields are legal (the PluginSpec contract rules).
2. `dependencies`: every lockfile line pins `name==version` with a sha256 hash, matches the
   manifest's dependencies and is on the sandbox image's allowlist.
3. `security`: a static AST policy over every Python file (subprocess, os.system/exec*/
   spawn*, ctypes, socket/HTTP clients unless network is permitted, importlib/__import__,
   eval/exec/compile, open() outside the scratch directory, dunder escapes, pickle/marshal,
   broker/trading SDKs and the Aureon order names).
4. `integrity`: the stored artifact re-hashes to `artifact_sha256`; the lockfile hash and the
   manifest's per-file digests match.
5. `tests`: the manifest's declared test cases run **in the sandbox** through a
   `SandboxRunner` (app/sandbox/protocol.py) at the isolation the trust level requires.
   No runner, or weaker isolation: the check fails (never run in-process).

Built-in versions are reviewed through pull requests: their evidence is the declared
test_refs plus the closure check against the committed lock.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import re
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.plugins.contract import (
    CAPABILITY_RE,
    PLUGIN_ID_RE,
    SECRET_REF_RE,
    SEMVER_RE,
    Category,
    Determinism,
    ExecutionMode,
    FilesystemAccess,
    NetworkAccess,
    SideEffect,
)

if TYPE_CHECKING:
    from app.models.plugins import PluginVersion
    from app.sandbox.protocol import SandboxRunner

BUNDLE_FORMAT = "aureon.bundle.v1"
EVIDENCE_KIND = "validation"
EVIDENCE_VERSION = 1
MAX_BUNDLE_BYTES = 2 * 1024 * 1024  # = the plugins.artifacts CHECK
MAX_FILES = 64
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_LINES = 20_000
MAX_TEST_CASES = 20
CHECKS = ("schema", "dependencies", "security", "integrity", "tests")
FILE_PATH_RE = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}(/[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}){0,3}$"
)
ALLOWED_SUFFIXES = (".py", ".json", ".txt", ".md", ".csv")
ENTRYPOINT_RE = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*){0,3}:[a-z_][a-z0-9_]*$")
LOCK_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[A-Za-z0-9.+!-]+)"
    r"(?P<hashes>( +--hash=sha256:[0-9a-f]{64})+)$"
)
# The sandbox image's installed distributions (workstream A publishes it). Absent: nothing
# is allowed, so any dependency fails validation (fail closed).
SANDBOX_LOCK_PATH = Path(__file__).resolve().parents[2] / "sandbox" / "requirements.lock"
# Zip members the platform writes next to the source files (covered by the bundle sha256).
MANIFEST_MEMBER = "aureon_bundle.json"
LOCKFILE_MEMBER = "requirements.lock"
_RESERVED_MEMBERS = frozenset({MANIFEST_MEMBER, LOCKFILE_MEMBER})
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class BundleError(Exception):
    """A bundle or manifest that cannot be accepted. `code` is stable."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


# --- manifest ----------------------------------------------------------------------------------


class DeclaredTest(BaseModel):
    """A declared, data-only test: run in the sandbox, its output compared."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    input: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    expect: dict[str, Any] | None = None  # exact output (None: only the schema is checked)
    expect_error: str | None = Field(default=None, max_length=64)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plugin_id: str = Field(max_length=100)
    version: str = Field(max_length=32)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=2000)
    category: Category
    capabilities: list[str] = Field(min_length=1, max_length=16)
    entrypoint: str = Field(max_length=200)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    config_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False}
    )
    determinism: Determinism = Determinism.deterministic
    idempotent: bool = True
    retry_eligible: bool = False
    side_effect: SideEffect = SideEffect.none
    timeout_seconds: int = Field(default=30, ge=1, le=900)
    memory_mb: int = Field(default=256, ge=16, le=4096)
    cpu_seconds: int = Field(default=30, ge=1, le=900)
    max_output_bytes: int = Field(default=1_000_000, ge=1024, le=8_000_000)
    max_input_bytes: int = Field(default=1_000_000, ge=1, le=5_000_000)
    permissions: list[str] = Field(default_factory=list, max_length=16)
    network: NetworkAccess = NetworkAccess.none
    network_hosts: list[str] = Field(default_factory=list, max_length=16)
    filesystem: FilesystemAccess = FilesystemAccess.none
    secret_refs: list[str] = Field(default_factory=list, max_length=8)
    approval_required: bool = False
    trust: Literal["reviewed", "untrusted"] = "untrusted"
    creation_method: Literal["imported", "ai_generated"] = "imported"
    author: str = Field(default="unknown", max_length=120)
    dependencies: list[tuple[str, str]] = Field(default_factory=list, max_length=32)
    ai_usage: Literal["none", "optional", "required"] = "none"
    tests: list[DeclaredTest] = Field(default_factory=list, max_length=MAX_TEST_CASES)
    # Phase 2 compatibility: a description without code (registered by catalogue sync for a
    # describe-only sandbox spec). Never validates, so it can never activate.
    describe_only: bool = False

    @field_validator("plugin_id")
    @classmethod
    def _pid(cls, v: str) -> str:
        if not PLUGIN_ID_RE.match(v):
            raise ValueError("plugin_id must be dotted lower-case (2-5 parts)")
        return v

    @field_validator("version")
    @classmethod
    def _ver(cls, v: str) -> str:
        if not SEMVER_RE.match(v):
            raise ValueError("version must be semver MAJOR.MINOR.PATCH")
        return v

    @field_validator("capabilities")
    @classmethod
    def _caps(cls, v: list[str]) -> list[str]:
        if not all(CAPABILITY_RE.match(c) for c in v):
            raise ValueError("bad capability")
        return sorted(set(v))

    @field_validator("secret_refs")
    @classmethod
    def _secrets(cls, v: list[str]) -> list[str]:
        if not all(SECRET_REF_RE.match(s) for s in v):
            raise ValueError("bad secret ref")
        return sorted(set(v))

    @field_validator("entrypoint")
    @classmethod
    def _entry(cls, v: str) -> str:
        if v and not ENTRYPOINT_RE.match(v):
            raise ValueError("entrypoint must be module:function inside the bundle")
        return v

    @property
    def ref(self) -> str:
        return f"{self.plugin_id}@{self.version}"

    def problems(self) -> list[str]:
        """The PluginSpec contract rules, for a sandbox plugin."""
        p: list[str] = []
        if self.side_effect in (SideEffect.internal_write, SideEffect.external_write) and not (
            self.approval_required
        ):
            p.append("write side effects require approval")
        if self.retry_eligible and not self.idempotent:
            p.append("only idempotent plugins may be retry-eligible")
        if self.determinism is Determinism.deterministic and self.ai_usage != "none":
            p.append("a deterministic plugin cannot use AI")
        if self.ai_usage != "none":
            p.append("sandbox plugins cannot call models (no AI gateway in the sandbox)")
        if self.side_effect is SideEffect.stop:
            p.append("stop is reserved for platform action wrappers")
        if self.network is NetworkAccess.none and self.network_hosts:
            p.append("network_hosts without network access")
        if self.filesystem is FilesystemAccess.read_data_root:
            p.append("sandbox plugins have no data-root access")
        for s in (self.input_schema, self.output_schema, self.config_schema):
            if s.get("type") != "object" or s.get("additionalProperties") is not False:
                p.append("schemas must be closed objects (additionalProperties: false)")
                break
        if not self.describe_only and not self.entrypoint:
            p.append("entrypoint is required")
        return p


# --- bundles -----------------------------------------------------------------------------------


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class Bundle:
    manifest: Manifest
    files: Mapping[str, str]
    lockfile: str

    def to_bytes(self) -> bytes:
        """The deterministic zip the sandbox supervisor unpacks (app/sandbox/supervisor.py):
        stored (no compression), sorted members, fixed timestamps and modes. Members: the
        source files, `aureon_bundle.json` (format + manifest) and, when present,
        `requirements.lock`. The sha256 of these bytes is the version's artifact_sha256, so
        it covers every file, the manifest and the lockfile."""
        members = dict(self.files)
        members[MANIFEST_MEMBER] = _canonical(
            {"format": BUNDLE_FORMAT, "manifest": self.manifest.model_dump(mode="json")}
        ).decode()
        if self.lockfile:
            members[LOCKFILE_MEMBER] = self.lockfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as z:
            for name in sorted(members):
                info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
                info.external_attr = 0o100644 << 16
                info.create_system = 3
                z.writestr(info, members[name].encode())
        return buf.getvalue()

    @property
    def sha256(self) -> str:
        return sha256_hex(self.to_bytes())

    @property
    def lockfile_sha256(self) -> str | None:
        return sha256_hex(self.lockfile.encode()) if self.lockfile else None

    def file_digests(self) -> dict[str, str]:
        return {p: sha256_hex(t.encode()) for p, t in sorted(self.files.items())}

    def stored_manifest(self) -> dict[str, Any]:
        """What plugins.artifacts.manifest records (no code): the declared fields, the file
        digests and the lockfile digest."""
        return {
            "format": BUNDLE_FORMAT,
            "plugin": self.manifest.ref,
            "entrypoint": self.manifest.entrypoint,
            "files": self.file_digests(),
            "lockfile_sha256": self.lockfile_sha256,
            "describe_only": self.manifest.describe_only,
        }


def build_bundle(
    manifest: Manifest | Mapping[str, Any], files: Mapping[str, str], lockfile: str
) -> Bundle:
    """Validate the shape and limits of a bundle (not its content: that is `validate`)."""
    try:
        m = manifest if isinstance(manifest, Manifest) else Manifest.model_validate(manifest)
    except ValidationError as exc:
        raise BundleError("invalid_manifest", f"{len(exc.errors())} manifest problem(s)") from None
    if len(files) > MAX_FILES:
        raise BundleError("bundle_too_large", f"at most {MAX_FILES} files")
    for path, content in files.items():
        if not isinstance(path, str) or not FILE_PATH_RE.match(path) or ".." in path:
            raise BundleError("bad_file_path", "file paths are relative POSIX names")
        if path in _RESERVED_MEMBERS:
            raise BundleError("bad_file_path", f"{path} is reserved")
        if not path.endswith(ALLOWED_SUFFIXES):
            raise BundleError("bad_file_type", "only .py .json .txt .md .csv files")
        if not isinstance(content, str) or "\x00" in content:
            raise BundleError("bad_file_content", "files are UTF-8 text")
        if len(content.encode()) > MAX_FILE_BYTES:
            raise BundleError("bundle_too_large", f"a file is larger than {MAX_FILE_BYTES} bytes")
    if not isinstance(lockfile, str) or len(lockfile) > 64_000 or "\x00" in lockfile:
        raise BundleError("bad_lockfile", "the lockfile is UTF-8 text up to 64 KB")
    b = Bundle(m, dict(files), lockfile.strip())
    if len(b.to_bytes()) > MAX_BUNDLE_BYTES:
        raise BundleError("bundle_too_large", f"a bundle is at most {MAX_BUNDLE_BYTES} bytes")
    if not m.describe_only:
        module = m.entrypoint.split(":")[0].replace(".", "/") + ".py"
        if module not in b.files:
            raise BundleError("entrypoint_missing", "the entrypoint module is not in the bundle")
    return b


def parse_bundle(data: bytes) -> Bundle:
    """The inverse of Bundle.to_bytes (canonical form required: re-encoding must give the
    same bytes, so the sha256 is unambiguous)."""
    if len(data) > MAX_BUNDLE_BYTES:
        raise BundleError("bundle_too_large", f"a bundle is at most {MAX_BUNDLE_BYTES} bytes")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            if len(infos) > MAX_FILES + len(_RESERVED_MEMBERS):
                raise BundleError("bundle_too_large", f"at most {MAX_FILES} files")
            if sum(i.file_size for i in infos) > MAX_BUNDLE_BYTES:
                raise BundleError("bundle_too_large", "bundle too large when unpacked")
            members = {i.filename: z.read(i).decode() for i in infos}
        doc = json.loads(members.pop(MANIFEST_MEMBER))
    except BundleError:
        raise
    except (zipfile.BadZipFile, KeyError, ValueError, UnicodeDecodeError, EOFError):
        raise BundleError("bad_bundle", "not a bundle") from None
    if not isinstance(doc, dict) or doc.get("format") != BUNDLE_FORMAT:
        raise BundleError("bad_bundle", "unknown bundle format")
    lockfile = members.pop(LOCKFILE_MEMBER, "")
    b = build_bundle(doc.get("manifest") or {}, members, lockfile)
    if b.to_bytes() != data:
        raise BundleError("bad_bundle", "bundle is not in canonical form")
    return b


def version_values_from_manifest(b: Bundle, *, sandbox_image: str | None = None) -> dict[str, Any]:
    """The immutable plugin_versions columns of an imported bundle (lifecycle: draft)."""
    m = b.manifest
    definition = {
        "manifest": m.model_dump(mode="json", exclude={"tests"}),
        "artifact_sha256": b.sha256,
    }
    return {
        "plugin_id": m.plugin_id,
        "version": m.version,
        # The Phase 2 checksum: over the declared definition + the bundle.
        "checksum": sha256_hex(_canonical(definition)),
        "input_schema": m.input_schema,
        "output_schema": m.output_schema,
        "config_schema": m.config_schema,
        "determinism": m.determinism.value,
        "idempotent": m.idempotent,
        "retry_eligible": m.retry_eligible,
        "side_effect": m.side_effect.value,
        "execution_mode": ExecutionMode.sandbox.value,
        "timeout_seconds": m.timeout_seconds,
        "limits": {
            "timeout_seconds": m.timeout_seconds,
            "max_input_bytes": m.max_input_bytes,
            "max_output_bytes": m.max_output_bytes,
            "memory_mb": m.memory_mb,
            "cpu_seconds": m.cpu_seconds,
        },
        "permissions": sorted(set(m.permissions)),
        "network": m.network.value,
        "filesystem": m.filesystem.value,
        "secret_refs": list(m.secret_refs),
        "approval_required": m.approval_required,
        "trust": m.trust,
        "creation_method": m.creation_method,
        # the sandbox executor's entrypoint (module:function inside the bundle)
        "source_ref": m.entrypoint,
        "wraps": None,
        "dependencies": [list(d) for d in m.dependencies],
        "test_refs": [f"bundle:{b.sha256[:12]}::{t.name}" for t in m.tests],
        "ai_usage": m.ai_usage,
        "replaces_ai_purpose": None,
        "artifact_sha256": b.sha256,
        "lockfile_sha256": b.lockfile_sha256,
        "sandbox_image": sandbox_image,
        "policy": {"network_hosts": sorted(set(m.network_hosts))} if m.network_hosts else {},
    }


# --- static security scan ----------------------------------------------------------------------

BANNED_MODULES = frozenset(
    {
        "subprocess", "ctypes", "cffi", "importlib", "imp", "pickle", "cPickle", "marshal",
        "shelve", "dill", "multiprocessing", "pty", "posix", "nt", "signal", "resource",
        "code", "codeop", "runpy", "pdb", "gc", "inspect", "sys", "builtins", "__builtin__",
        "_thread", "mmap", "fcntl", "termios", "socketserver", "asyncio.subprocess",
        "webbrowser", "shutil", "tempfile", "glob", "zipimport", "pkgutil",
        # Aureon platform and trading code is never importable from a bundle.
        "app", "aureon", "orders", "aureon.orders",
        # Broker / trading SDKs.
        "MetaTrader5", "mt5", "dhanhq", "kiteconnect", "alpaca", "alpaca_trade_api", "ccxt",
        "ib_insync", "ibapi", "binance", "oandapyV20", "fyers_apiv3", "smartapi", "upstox_client",
    }
)  # fmt: skip
NETWORK_MODULES = frozenset(
    {"socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx", "aiohttp", "ftplib",
     "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc", "websockets", "websocket", "grpc"}
)  # fmt: skip
BANNED_CALLS = frozenset(
    {"eval", "exec", "compile", "__import__", "breakpoint", "input", "globals", "locals",
     "vars", "getattr", "setattr", "delattr", "memoryview"}
)  # fmt: skip
BANNED_ATTRS = frozenset(
    {"system", "popen", "spawn", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
     "spawnve", "spawnvp", "spawnvpe", "execl", "execle", "execlp", "execlpe", "execv",
     "execve", "execvp", "execvpe", "fork", "forkpty", "kill", "killpg", "putenv", "unsetenv",
     "environ", "getenv", "environb", "chdir", "chmod", "chown", "remove", "unlink", "rmdir",
     "removedirs", "rename", "replace", "symlink", "link", "listdir", "scandir", "walk",
     "startfile", "setuid", "setgid", "chroot",
     # The Aureon execution boundary (tests/test_aureon_unit.py), minus the generic
     # `initialize`, which is refused through the MetaTrader5 import instead.
     "order_send", "order_check", "positions_get", "TRADE_ACTION_DEAL", "TRADE_ACTION_SLTP"}
)  # fmt: skip
ALLOWED_DUNDERS = frozenset({"__init__", "__name__", "__doc__", "__all__", "__post_init__"})
SCRATCH_PREFIX = "/tmp/"  # noqa: S108 - the sandbox's per-run tmpfs, not a host path


@dataclass
class ScanResult:
    findings: list[dict[str, Any]] = field(default_factory=list)
    files: int = 0
    lines: int = 0

    @property
    def ok(self) -> bool:
        return not self.findings


def _finding(out: ScanResult, path: str, node: ast.AST | None, rule: str) -> None:
    if len(out.findings) < 200:
        out.findings.append({"file": path, "line": getattr(node, "lineno", 0), "rule": rule})


def _module_banned(name: str, *, network: bool) -> str | None:
    top = name.split(".")[0]
    if name in BANNED_MODULES or top in BANNED_MODULES:
        return f"import:{top}"
    if top in NETWORK_MODULES and not network:
        return f"network_import:{top}"
    if top == "os" and name != "os" and name not in ("os.path",):
        return f"import:{name}"
    return None


def scan_source(
    path: str, source: str, *, network: bool, scratch: bool, local_modules: frozenset[str]
) -> ScanResult:
    """The AST policy for one file. Defense in depth: the sandbox is the boundary (read-only
    root, no network, no capabilities); this refuses code that tries to cross it."""
    out = ScanResult(files=1, lines=source.count("\n") + 1)
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        _finding(out, path, None, "syntax_error")
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in local_modules:
                    continue
                if rule := _module_banned(a.name, network=network):
                    _finding(out, path, node, rule)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: inside the bundle
                continue
            mod = node.module or ""
            if mod.split(".")[0] in local_modules:
                continue
            if rule := _module_banned(mod, network=network):
                _finding(out, path, node, rule)
            for a in node.names:
                if rule := _module_banned(f"{mod}.{a.name}", network=network):
                    if not _module_banned(mod, network=network):
                        _finding(out, path, node, rule)
                if a.name in BANNED_ATTRS or a.name in BANNED_CALLS:
                    _finding(out, path, node, f"name:{a.name}")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in BANNED_CALLS:
                _finding(out, path, node, f"call:{fn.id}")
            elif isinstance(fn, ast.Name) and fn.id == "open":
                target = node.args[0] if node.args else None
                literal = isinstance(target, ast.Constant) and isinstance(target.value, str)
                if not (scratch and literal and str(target.value).startswith(SCRATCH_PREFIX)):  # type: ignore[union-attr]
                    _finding(out, path, node, "open_outside_scratch")
        elif isinstance(node, ast.Attribute):
            if node.attr in BANNED_ATTRS:
                _finding(out, path, node, f"attr:{node.attr}")
            elif (
                node.attr.startswith("__")
                and node.attr.endswith("__")
                and node.attr not in ALLOWED_DUNDERS
            ):
                _finding(out, path, node, f"dunder:{node.attr}")
            elif node.attr in ("open", "read_text", "write_text", "read_bytes", "write_bytes"):
                if not scratch:
                    _finding(out, path, node, f"file_access:{node.attr}")
        elif isinstance(node, ast.Name):
            # `input` is also the sandbox entrypoint's first parameter (run(input, config)):
            # only a call to it is refused (above), not the name.
            if (
                node.id in BANNED_CALLS
                and node.id != "input"
                and not isinstance(node.ctx, ast.Store)
            ):
                _finding(out, path, node, f"name:{node.id}")
            elif node.id in ("__builtins__", "__loader__", "__spec__", "__file__"):
                _finding(out, path, node, f"dunder:{node.id}")
    return out


def scan_bundle(b: Bundle) -> ScanResult:
    m = b.manifest
    network = m.network is NetworkAccess.allowlist
    scratch = m.filesystem is FilesystemAccess.scratch
    local = frozenset(p.split("/")[0].removesuffix(".py") for p in b.files if p.endswith(".py"))
    total = ScanResult()
    for path, src in sorted(b.files.items()):
        if not path.endswith(".py"):
            continue
        r = scan_source(path, src, network=network, scratch=scratch, local_modules=local)
        total.findings.extend(r.findings)
        total.files += 1
        total.lines += r.lines
    if total.lines > MAX_TOTAL_LINES:
        _finding(total, "*", None, "too_many_lines")
    return total


# --- dependencies ------------------------------------------------------------------------------


def parse_lockfile(text: str) -> tuple[dict[str, str], list[str]]:
    """`{normalised name: version}` and problems."""
    pins: dict[str, str] = {}
    problems: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LOCK_LINE_RE.match(line)
        if not m:
            problems.append("lockfile lines are name==version --hash=sha256:<64 hex>")
            continue
        name = re.sub(r"[-_.]+", "-", m.group("name")).lower()
        if name in pins:
            problems.append(f"duplicate pin {name}")
        pins[name] = m.group("version")
    return pins, problems


def sandbox_allowlist(path: Path = SANDBOX_LOCK_PATH) -> dict[str, str]:
    """The distributions preinstalled in the sandbox image (`name==version` lines)."""
    if not path.exists():
        return {}
    pins: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.split("#")[0].strip()
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.+!-]+)", line)
        if m:
            pins[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(2)
    return pins


# --- the pipeline ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ValidationContext:
    runner: SandboxRunner | None = None
    allowlist: Mapping[str, str] | None = None  # None: the sandbox image lock file
    settings: Any = None  # PolicySettings (isolation minimums)


def _check(name: str, ok: bool, **detail: Any) -> dict[str, Any]:
    return {"name": name, "status": "passed" if ok else "failed", **detail}


def evidence_digest(evidence: Mapping[str, Any]) -> str:
    """sha256 of the evidence without its own digest (what the approval binds)."""
    body = {k: v for k, v in evidence.items() if k != "digest"}
    return sha256_hex(_canonical(body))


def check_schema(row: PluginVersion, b: Bundle) -> dict[str, Any]:
    m = b.manifest
    problems = m.problems()
    expected = version_values_from_manifest(b)
    for col in ("plugin_id", "version", "input_schema", "output_schema", "config_schema",
                "side_effect", "network", "filesystem", "trust", "creation_method",
                "approval_required", "timeout_seconds", "artifact_sha256"):  # fmt: skip
        if getattr(row, col) != expected[col]:
            problems.append(f"row and manifest differ: {col}")
    if sorted(row.secret_refs or []) != list(m.secret_refs):
        problems.append("row and manifest differ: secret_refs")
    if m.describe_only:
        problems.append("describe-only bundle: no code to run")
    return _check("schema", not problems, problems=problems[:20])


def check_dependencies(b: Bundle, allowlist: Mapping[str, str]) -> dict[str, Any]:
    pins, problems = parse_lockfile(b.lockfile)
    declared = {re.sub(r"[-_.]+", "-", d).lower(): spec for d, spec in b.manifest.dependencies}
    if set(declared) != set(pins):
        problems.append("lockfile and manifest dependencies differ")
    for name, version in sorted(pins.items()):
        spec = declared.get(name, "")
        if spec and spec != f"=={version}":
            problems.append(f"{name}: manifest must pin =={version}")
        if allowlist.get(name) != version:
            problems.append(f"{name}=={version} is not installed in the sandbox image")
    return _check(
        "dependencies",
        not problems,
        problems=problems[:20],
        pins=dict(sorted(pins.items())),
        lockfile_sha256=b.lockfile_sha256,
    )


def check_security(b: Bundle) -> dict[str, Any]:
    r = scan_bundle(b)
    return _check("security", r.ok, findings=r.findings[:50], files=r.files, lines=r.lines)


def check_integrity(
    row: PluginVersion, content: bytes | None
) -> tuple[dict[str, Any], Bundle | None]:
    if content is None:
        return _check("integrity", False, problems=["artifact missing"]), None
    actual = sha256_hex(content)
    problems = []
    if actual != row.artifact_sha256:
        problems.append("artifact sha256 differs from the version")
    try:
        b = parse_bundle(content)
    except BundleError as exc:
        return _check("integrity", False, problems=[*problems, exc.code]), None
    if b.lockfile_sha256 != row.lockfile_sha256:
        problems.append("lockfile sha256 differs from the version")
    return (
        _check(
            "integrity",
            not problems,
            problems=problems,
            artifact_sha256=actual,
            lockfile_sha256=b.lockfile_sha256,
            files=b.file_digests(),
        ),
        b,
    )


def _schema_problems(schema: Mapping[str, Any], value: Any) -> list[str]:
    """A small, total structural check (top level): required keys present, no undeclared
    keys when the schema is closed, JSON types of declared properties."""
    if not isinstance(value, dict):
        return ["output is not an object"]
    props = schema.get("properties", {}) or {}
    problems = [f"missing {k}" for k in schema.get("required", []) if k not in value]
    if schema.get("additionalProperties") is False:
        problems += [f"undeclared {k}" for k in value if k not in props]
    types: dict[str, type | tuple[type, ...]] = {
        "string": str, "integer": int, "number": (int, float), "boolean": bool,
        "object": dict, "array": list, "null": type(None),
    }  # fmt: skip
    for k, v in value.items():
        t = (props.get(k) or {}).get("type")
        if isinstance(t, str) and t in types:
            ok = isinstance(v, types[t]) and not (
                t in ("integer", "number") and isinstance(v, bool)
            )
            if not ok:
                problems.append(f"{k} is not {t}")
    return problems[:20]


async def check_tests(row: PluginVersion, b: Bundle, ctx: ValidationContext) -> dict[str, Any]:
    from app.runtime.policy import ISOLATION_RANK, DefaultPolicySettings, required_isolation
    from app.sandbox.protocol import SandboxJob, SandboxLimits

    m = b.manifest
    if not m.tests:
        return _check("tests", False, problems=["no declared test cases"], cases=[])
    if ctx.runner is None:
        return _check("tests", False, problems=["sandbox unavailable: tests not run"], cases=[])
    need = required_isolation(row, ctx.settings or DefaultPolicySettings())
    have = await ctx.runner.available_isolation()
    if have is None or ISOLATION_RANK[have] < ISOLATION_RANK[need]:
        return _check(
            "tests",
            False,
            problems=[f"sandbox isolation {have or 'none'} below required {need.value}"],
            cases=[],
        )
    cases = []
    data = b.to_bytes()
    for t in m.tests:
        job = SandboxJob(
            job_id=uuid.uuid4(),
            plugin_ref=m.ref,
            artifact_sha256=b.sha256,
            bundle=data,
            entrypoint=m.entrypoint,
            input=t.input,
            config=t.config,
            limits=SandboxLimits(
                timeout_seconds=m.timeout_seconds,
                cpu_seconds=min(m.cpu_seconds, m.timeout_seconds),
                cpus=1.0,
                memory_mb=m.memory_mb,
                pids=32,
                tmpfs_mb=16,
                max_output_bytes=m.max_output_bytes,
            ),
            isolation_required=need,
            labels={"purpose": "validation", "test": t.name},
        )
        res = await ctx.runner.run(job)
        problems: list[str] = []
        if t.expect_error is not None:
            if res.status != "failed" or res.error_code != t.expect_error:
                problems.append(f"expected error {t.expect_error}, got {res.status}")
        elif res.status != "succeeded":
            problems.append(f"status {res.status} ({res.error_code or 'no code'})")
        else:
            problems += _schema_problems(m.output_schema, res.output)
            if t.expect is not None and res.output != t.expect:
                problems.append("output differs from the expected output")
        if res.isolation is None or ISOLATION_RANK[res.isolation] < ISOLATION_RANK[need]:
            problems.append("ran below the required isolation")
        cases.append(
            {
                "name": t.name,
                "status": "passed" if not problems else "failed",
                "problems": problems,
                "isolation": res.isolation.value if res.isolation else None,
                "sandbox_status": res.status,
                "cpu_ms": res.cpu_ms,
                "peak_memory_bytes": res.peak_memory_bytes,
                "resource_source": res.resource_source,
                "wall_ms": res.wall_ms,
            }
        )
    ok = all(c["status"] == "passed" for c in cases)
    return _check("tests", ok, cases=cases, isolation_required=need.value)


async def validate_sandbox_version(
    row: PluginVersion, content: bytes | None, ctx: ValidationContext
) -> dict[str, Any]:
    """Run every check (all of them, even after a failure, so the evidence is complete)."""
    integrity, b = check_integrity(row, content)
    checks = [integrity]
    if b is None:
        checks += [
            _check(n, False, problems=["no readable bundle"]) for n in CHECKS if n != "integrity"
        ]
    else:
        allow = ctx.allowlist if ctx.allowlist is not None else sandbox_allowlist()
        checks += [check_schema(row, b), check_dependencies(b, allow), check_security(b)]
        checks.append(await check_tests(row, b, ctx))
    return finish_evidence(row, checks)


def validate_builtin_version(row: PluginVersion, spec: Any) -> dict[str, Any]:
    """Built-ins: reviewed in pull requests. Evidence = declared tests + closure vs lock."""
    from app.plugins import closure as closure_mod
    from app.plugins.contract import source_checksum

    checks: list[dict[str, Any]] = []
    if spec is None or spec.handler is None:
        checks.append(_check("schema", False, problems=["no in-process handler in this build"]))
        checks += [_check(n, False, problems=["not evaluated"]) for n in CHECKS[1:]]
        return finish_evidence(row, checks)
    same = source_checksum(spec) == row.checksum
    checks.append(_check("schema", same, problems=[] if same else ["checksum differs"]))
    c = closure_mod.closure_for_spec(spec)
    assert c is not None
    checks.append(_check("dependencies", True, distributions=dict(sorted(c.distributions.items()))))
    checks.append(_check("security", True, review="repository code (pull request review)"))
    entry = closure_mod.locked_entry(spec.ref)
    code_ok = entry is not None and closure_mod.code_matches_lock(c, entry)
    recorded_ok = row.closure_checksum in (None, c.checksum)
    checks.append(
        _check(
            "integrity",
            code_ok and recorded_ok,
            closure_checksum=c.checksum,
            problems=[
                *([] if code_ok else ["closure differs from catalogue.lock.json"]),
                *([] if recorded_ok else ["closure differs from the recorded closure"]),
            ],
        )
    )
    refs = list(spec.provenance.test_refs)
    checks.append(_check("tests", bool(refs), kind="declared_test_refs", test_refs=refs))
    return finish_evidence(row, checks)


def finish_evidence(row: PluginVersion, checks: Sequence[dict[str, Any]]) -> dict[str, Any]:
    by_name = {c["name"]: c for c in checks}
    passed = all(by_name.get(n, {}).get("status") == "passed" for n in CHECKS)
    ev: dict[str, Any] = {
        "kind": EVIDENCE_KIND,
        "version": EVIDENCE_VERSION,
        "plugin": f"{row.plugin_id}@{row.version}",
        "checksum": row.checksum,
        "artifact_sha256": row.artifact_sha256,
        "lockfile_sha256": row.lockfile_sha256,
        "closure_checksum": row.closure_checksum,
        "checks": [by_name[n] for n in CHECKS if n in by_name],
        "passed": passed,
    }
    ev["digest"] = evidence_digest(ev)
    return ev


def evidence_problems(row: PluginVersion, evidence: Mapping[str, Any] | None) -> list[str]:
    """Why `evidence` does not support activating `row` ([] = it does)."""
    if not evidence or evidence.get("kind") != EVIDENCE_KIND:
        return ["no validation evidence"]
    problems = []
    if evidence.get("digest") != evidence_digest(evidence):
        problems.append("evidence digest does not match its content")
    if evidence.get("plugin") != f"{row.plugin_id}@{row.version}":
        problems.append("evidence is for another version")
    if evidence.get("artifact_sha256") != row.artifact_sha256:
        problems.append("evidence is for another artifact")
    if evidence.get("checksum") != row.checksum:
        problems.append("evidence is for another checksum")
    names = {c.get("name"): c.get("status") for c in evidence.get("checks", [])}
    problems += [f"check {n} not passed" for n in CHECKS if names.get(n) != "passed"]
    if evidence.get("passed") is not True:
        problems.append("validation did not pass")
    return problems


def decode_files(files: Mapping[str, str], encoding: str) -> dict[str, str]:
    """Import helper: base64 or plain text file contents."""
    if encoding == "text":
        return dict(files)
    out = {}
    for p, v in files.items():
        try:
            out[p] = base64.b64decode(v, validate=True).decode()
        except (ValueError, UnicodeDecodeError):
            raise BundleError("bad_file_content", "files are base64 of UTF-8 text") from None
    return out


__all__ = [
    "BUNDLE_FORMAT",
    "CHECKS",
    "Bundle",
    "BundleError",
    "DeclaredTest",
    "Manifest",
    "ScanResult",
    "ValidationContext",
    "build_bundle",
    "check_security",
    "evidence_digest",
    "evidence_problems",
    "finish_evidence",
    "parse_bundle",
    "parse_lockfile",
    "scan_bundle",
    "scan_source",
    "validate_builtin_version",
    "validate_sandbox_version",
    "version_values_from_manifest",
]
