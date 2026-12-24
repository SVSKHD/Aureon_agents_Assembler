"""Static validation of a generated plugin package (Phase 4, Workstream D;
docs/platform/PHASE_4_ARCHITECTURE.md section 1.6).

`validate_package` reads a `PluginPackage` as DATA and returns a `StaticReport` with one
`StaticCheck` per name in `contracts.STATIC_CHECKS`, in order. It is pure and deterministic,
never raises (an internal error becomes a failed check with code `internal_error`) and never
imports, compiles to bytecode or runs the package: it only uses `ast.parse`, the bundle
zip writer/reader of app/plugins/validation.py, regular expressions and JSON.

Static analysis is DEFENSE IN DEPTH, not the security boundary. Python is too dynamic for an
AST policy to prove a program harmless; these rules refuse the known escape shapes so that a
hostile package fails early and cheaply, with a stable code a reviewer can read. The boundary
is the sandbox (gVisor `runsc`, read-only root, no network, no capabilities, seccomp, cgroup
limits). Every check's detail says so (`"boundary": "sandbox"`), and a passing report
authorises nothing by itself: executable tests stay `blocked` until approved isolation
exists, and activation needs sandbox evidence plus a human approval.

Rules beyond the Phase 3 bundle scan (`validation.scan_source`, which is reused as is):

* imports: a stdlib ALLOWLIST (`ALLOWED_MODULES`); everything else is refused. Explicitly
  denied modules (`DENIED_MODULES`) get the code `import_denied` and a reason, the rest
  `import_not_allowed`. `os` is refused entirely (the Phase 3 scan allows `os` / `os.path`).
* no import-time side effects: module and class bodies hold only imports, docstrings,
  constant assignments (literals and a few pure constructors such as `frozenset` and
  `re.compile`), function and class definitions with allowlisted decorators, and an
  `if __name__ == "__main__":` guard.
* reflection: any attribute starting with `_` (except `self._x` / `cls._x`, `__init__`,
  `__post_init__`), dunder names, string literals naming a dunder, frame/code attributes
  (`gi_frame`, `f_globals`, ...), `type(name, bases, ns)`, `hasattr` with a computed name,
  `str.format` on a non-literal template, `format_map`, attribute fields in literal format
  templates, metaclasses and import-time-hook dunder methods (`__init_subclass__`, `__del__`).
* the entrypoint: plugin.py defines a synchronous top-level `run(input, config)` (the sandbox
  supervisor calls `fn(input, config)`).

Never echoed: secret values (findings name the pattern and the location only) and package
text (messages carry bounded identifiers such as a module name).
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from pydantic import ValidationError

from app.ai import redact as ai_redact
from app.builder.contracts import (
    STATIC_CHECKS,
    STATIC_VALIDATION_VERSION,
    CapabilitySpec,
    CheckStatus,
    CompileReport,
    PluginPackage,
    StaticCheck,
    StaticProblem,
    StaticReport,
)
from app.builder.settings import BuilderSettings
from app.plugins import redact as plugin_redact
from app.plugins import validation
from app.plugins.schema_check import UnsupportedPattern, bounded_validator

BOUNDARY = "sandbox"
EXECUTABLE_TESTS_REASON = "sandbox_unavailable: approved gVisor (runsc) isolation is not installed"
WORKFLOW_COMPILE_REASON = (
    "plugin is a draft; a workflow using it compiles only after sandbox validation, "
    "approval and activation"
)

# --- package layout -------------------------------------------------------------------------

PLUGIN_FILE = "plugin.py"
TEST_FILE = "tests/test_plugin.py"
README_FILE = "README.md"
PROVENANCE_FILE = "PROVENANCE.json"
REQUIRED_FILES = (PLUGIN_FILE, TEST_FILE, README_FILE)
OPTIONAL_FILES = (PROVENANCE_FILE,)
ENTRYPOINT = "plugin:run"

# Absolute resource caps for a generated plugin (contracts.LimitsSpec bounds as well).
CAP_TIMEOUT_SECONDS = 120
CAP_MEMORY_MB = 512
CAP_CPU_SECONDS = 60
CAP_MAX_OUTPUT_BYTES = 2_000_000
CAP_MAX_INPUT_BYTES = 5_000_000

# JSON Schema bounds: the workflow compiler's SR-02 bounds (app/workflows/compiler.py
# MAX_SCHEMA_DEPTH / MAX_SCHEMA_NODES; the values are repeated, not imported, to keep this
# module free of the compiler's import graph).
MAX_SCHEMA_DEPTH = 32
MAX_SCHEMA_NODES = 10_000
MAX_MAP_PROPERTIES = 1000  # a typed map (rows keyed by column) is bounded

# --- import policy --------------------------------------------------------------------------

# The stdlib modules a generated plugin may import (the sandbox image is the CPython 3.12
# stdlib only: sandbox/Dockerfile). Pure computation, no I/O, no clock, no randomness.
#   re: Python's backtracking engine. A catastrophic pattern only burns the plugin's own
#       cpu_seconds inside the sandbox; schema patterns, which the PLATFORM evaluates, must
#       be RE2-compatible (the `schemas` check).
#   hashlib / hmac / base64: checksum and encoding plugins; pure functions of their input.
#   functools: reduce / lru_cache / partial are harmless; the dangerous targets (getattr,
#       eval, ...) are refused as names wherever they appear.
#   csv: works on in-memory iterables (io and open are refused, so it cannot reach files).
ALLOWED_MODULES = frozenset(
    {
        "__future__", "abc", "base64", "bisect", "calendar", "cmath", "collections",
        "collections.abc", "contextlib", "copy", "csv", "dataclasses", "datetime", "decimal",
        "difflib", "enum", "fractions", "functools", "hashlib", "heapq", "hmac", "html",
        "ipaddress", "itertools", "json", "math", "numbers", "pprint", "re", "reprlib",
        "statistics", "string", "textwrap", "typing", "unicodedata",
    }
)  # fmt: skip
# Test files may also import the plugin under test and unittest. pytest is NOT available:
# the sandbox image has no third-party packages.
TEST_EXTRA_MODULES = frozenset({"unittest", "plugin"})

# Refused with a reason (anything not in the allowlist is refused anyway; these get the more
# specific `import_denied` code). validation.BANNED_MODULES and NETWORK_MODULES also apply.
DENIED_MODULES: Mapping[str, str] = {
    "os": "process, environment and filesystem access",
    "io": "file objects (io.open, FileIO)",
    "pathlib": "filesystem access",
    "codecs": "codecs.open file access and codec registry hooks",
    "operator": "attrgetter/methodcaller reach attributes by computed name (dunder escape)",
    "types": "constructs code and function objects",
    "socket": "network",
    "ssl": "network",
    "select": "network and file descriptors",
    "selectors": "network and file descriptors",
    "threading": "concurrency outside the supervisor",
    "concurrent": "concurrency outside the supervisor",
    "asyncio": "event loops, subprocesses and sockets",
    "multiprocessing": "processes",
    "subprocess": "processes",
    "ctypes": "native memory access",
    "random": "nondeterministic",
    "secrets": "nondeterministic",
    "uuid": "nondeterministic; uuid1 may run host commands",
    "time": "clock (nondeterministic) and sleep",
    "zoneinfo": "reads host tz files",
    "locale": "host environment",
    "platform": "host environment and commands",
    "sysconfig": "host environment",
    "sys": "interpreter internals",
    "traceback": "frame access and source file reads",
    "linecache": "source file reads",
    "logging": "file handlers",
    "weakref": "object graph introspection",
    "copyreg": "pickle hooks",
    "sqlite3": "files",
    "dbm": "files",
    "zipfile": "files and decompression bombs",
    "tarfile": "files and decompression bombs",
    "gzip": "files and decompression bombs",
    "bz2": "files and decompression bombs",
    "lzma": "files and decompression bombs",
    "zlib": "decompression bombs",
    "xml": "entity expansion and external entities",
    "email": "large parsing surface; not needed",
    "pytest": "not installed in the sandbox image (stdlib only)",
}

# --- AST policy -----------------------------------------------------------------------------

# Calls allowed in import-time constant expressions (pure, bounded constructors).
_CONST_CALLS = frozenset(
    {
        "frozenset", "set", "tuple", "list", "dict", "int", "float", "str", "bytes", "bool",
        "range", "re.compile", "Decimal", "decimal.Decimal", "Fraction", "fractions.Fraction",
        "namedtuple", "collections.namedtuple", "TypeVar", "typing.TypeVar", "NewType",
        "typing.NewType", "field", "dataclasses.field", "compile_re",
    }
)  # fmt: skip
_DECORATORS = frozenset(
    {
        "staticmethod", "classmethod", "property", "dataclass", "dataclasses.dataclass",
        "lru_cache", "functools.lru_cache", "cache", "functools.cache", "total_ordering",
        "functools.total_ordering", "wraps", "functools.wraps", "unique", "enum.unique",
        "abstractmethod", "abc.abstractmethod", "cached_property", "functools.cached_property",
    }
)  # fmt: skip
_ALLOWED_DUNDER_ATTRS = frozenset({"__init__", "__post_init__"})
_ALLOWED_DUNDER_STORES = frozenset({"__all__", "__version__", "__author__"})
# Dunder methods whose definition runs code at import time, at garbage collection or on
# unpickling, or intercepts attribute access.
_DENIED_DUNDER_DEFS = frozenset(
    {
        "__del__", "__init_subclass__", "__set_name__", "__class_getitem__",
        "__getattribute__", "__getattr__", "__reduce__", "__reduce_ex__", "__setstate__",
        "__getstate__", "__new__", "__prepare__", "__instancecheck__", "__subclasscheck__",
    }
)  # fmt: skip
# Frame, code and generator internals: reach globals and builtins without a dunder.
_FRAME_ATTRS = frozenset(
    {
        "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await", "ag_frame",
        "ag_code", "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "tb_frame",
        "tb_next", "co_code", "co_consts", "func_globals", "mro", "get_type_hints",
        "ForwardRef", "make_dataclass", "format_map", "Formatter", "settrace", "setprofile",
    }
)  # fmt: skip
_EXTRA_BANNED_NAMES = frozenset(
    {"open", "exit", "quit", "help", "copyright", "credits", "license", "__build_class__"}
)
_DUNDER_IN_STRING = re.compile(r"__[A-Za-z][A-Za-z0-9_]*__")
_FORMAT_FIELD_ATTR = re.compile(r"\{[^{}]*[.\[][^{}]*\}")
# Broker / order calls: the generic names plus the Aureon execution boundary of the import
# denylist (app/plugins/validation.py BANNED_ATTRS, the one place that spells them).
_TRADING_NAMES = frozenset({"place_order", "submit_order", "modify_order"}) | frozenset(
    n for n in validation.BANNED_ATTRS if n.startswith(("order_", "positions_", "TRADE_"))
)

# --- secrets --------------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer_token", plugin_redact._STRONG_PATTERNS[0]),
    ("basic_auth", plugin_redact._STRONG_PATTERNS[1]),
    ("api_key_sk", plugin_redact._STRONG_PATTERNS[2]),
    ("github_token", plugin_redact._STRONG_PATTERNS[3]),
    ("slack_token", plugin_redact._STRONG_PATTERNS[4]),
    ("aws_access_key", plugin_redact._STRONG_PATTERNS[5]),
    ("jwt", plugin_redact._STRONG_PATTERNS[6]),
    ("private_key", plugin_redact._STRONG_PATTERNS[7]),
    ("url_credentials", ai_redact._URL_CREDS),
    ("jwt", ai_redact._JWT),
    ("api_key", ai_redact._KEYS),
    ("webhook_token", ai_redact._DISCORD_WEBHOOK),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY")),
)
# `password = ...` style assignments in prose (README, JSON); code is checked through the AST.
_KEY_VALUE_PATTERN = plugin_redact._STRONG_PATTERNS[8]
# Weak "looks random" patterns: plugin.py string literals only (tests legitimately hold
# digests as expected outputs).
_WEAK_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("long_hex", plugin_redact._WEAK_PATTERNS[0]),
    ("long_base64", plugin_redact._WEAK_PATTERNS[1]),
)
_TOKENISH = re.compile(r"^[A-Za-z0-9+/=_-]+$")
ENTROPY_MIN_CHARS = 32
ENTROPY_MIN_BITS = 4.0

# --- dependencies ---------------------------------------------------------------------------

_DEP_URL = re.compile(r"(?i)(^|\s|@)(https?|ftp|file|git\+[a-z]+|svn|hg)(\+|:)")
_DEP_PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==\S+")


# --- helpers --------------------------------------------------------------------------------


class _Collector:
    def __init__(self) -> None:
        self.problems: list[StaticProblem] = []

    def add(
        self, code: str, message: str, path: str | None = None, line: int | None = None
    ) -> None:
        if len(self.problems) < 200:
            self.problems.append(
                StaticProblem(code=code, message=message[:300], path=path, line=line)
            )


def _short(text: Any, limit: int = 80) -> str:
    s = str(text)
    return s if len(s) <= limit else s[:limit] + "..."


def _check(name: str, c: _Collector, **detail: Any) -> StaticCheck:
    status = CheckStatus.failed if c.problems else CheckStatus.passed
    return StaticCheck(
        name=name, status=status, problems=c.problems, detail={"boundary": BOUNDARY, **detail}
    )


def _py_files(package: PluginPackage) -> list[tuple[str, str]]:
    return sorted((p, s) for p, s in package.files.items() if p.endswith(".py"))


# PEP 263: a coding cookie in the first two lines changes how the stored bytes are decoded
# (`# -*- coding: utf-7 -*-` turns a "comment" into code). Only UTF-8 is accepted.
_CODING_COOKIE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")


def _foreign_coding(source: str) -> str | None:
    """The declared encoding of a file whose cookie is not UTF-8, else None."""
    for line in source.encode().splitlines()[:2]:
        m = _CODING_COOKIE.match(line)
        if m:
            enc = m.group(1).decode("ascii", "replace").lower().replace("_", "-")
            return None if enc in ("utf-8", "utf8") else enc
    return None


def _parse(path: str, source: str) -> ast.Module | None:
    """Parse the stored bytes (what an interpreter would compile), never the str alone."""
    raw = source.encode()
    if len(raw) > validation.MAX_FILE_BYTES or _foreign_coding(source) is not None:
        return None
    try:
        return ast.parse(raw, filename=path, feature_version=(3, 12))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _docstring_nodes(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                out.add(id(body[0].value))
    return out


def _local_modules(package: PluginPackage) -> frozenset[str]:
    return frozenset(
        p.split("/")[0].removesuffix(".py") for p in package.files if p.endswith(".py")
    )


def _manifest_bool(manifest: Mapping[str, Any], key: str) -> Any:
    return manifest.get(key) if isinstance(manifest, Mapping) else None


# --- 1. manifest ----------------------------------------------------------------------------


def _check_manifest(
    package: PluginPackage,
    spec: CapabilitySpec,
    settings: BuilderSettings,
    builtin_ids: frozenset[str],
) -> StaticCheck:
    c = _Collector()
    raw = package.manifest
    try:
        m = validation.Manifest.model_validate(raw)
    except ValidationError as exc:
        for err in exc.errors()[:20]:
            loc = ".".join(str(x) for x in err.get("loc", ()))
            c.add("invalid_manifest", f"manifest field {_short(loc, 60)}: {err.get('type')}")
        return _check("manifest", c)
    for p in m.problems():
        c.add("manifest_rule", p)

    expected: dict[str, Any] = {
        "trust": "untrusted",
        "creation_method": "ai_generated",
        "ai_usage": "none",
        "network": "none",
        "network_hosts": [],
        "filesystem": "none",
        "secret_refs": [],
        "permissions": [],
        "side_effect": "none",
        "dependencies": [],
        "entrypoint": ENTRYPOINT,
        "describe_only": False,
        "approval_required": False,
    }
    dumped = m.model_dump(mode="json")
    for key, want in expected.items():
        if dumped.get(key) != want:
            c.add(f"forged_{key}", f"a generated plugin must have {key} = {json.dumps(want)}")

    if m.plugin_id != spec.plugin_id:
        c.add("spec_mismatch_plugin_id", "manifest plugin_id differs from the spec")
    if m.version != spec.version:
        c.add("spec_mismatch_version", "manifest version differs from the spec")
    for key in ("name", "description", "category"):
        if str(dumped.get(key)) != str(getattr(spec, key)):
            c.add(f"spec_mismatch_{key}", f"manifest {key} differs from the spec")
    if sorted(set(m.capabilities)) != sorted(set(spec.capabilities)):
        c.add("spec_mismatch_capabilities", "manifest capabilities differ from the spec")

    ns = settings.BUILDER_GENERATED_NAMESPACE
    if not m.plugin_id.startswith(f"{ns}."):
        c.add("id_outside_namespace", f"generated plugin ids start with '{ns}.'")
    if m.plugin_id in builtin_ids:
        c.add("id_is_builtin", "the id belongs to a built-in plugin")

    files = set(package.files)
    for f in REQUIRED_FILES:
        if f not in files:
            c.add("missing_file", f"{f} is required", path=f)
    for _f in sorted(files - set(REQUIRED_FILES) - set(OPTIONAL_FILES)):
        c.add("unexpected_file", "only plugin.py, tests/test_plugin.py, README.md, PROVENANCE.json")
    return _check(
        "manifest",
        c,
        plugin=f"{m.plugin_id}@{m.version}",
        trust=m.trust,
        creation_method=m.creation_method,
        determinism=m.determinism.value,
    )


# --- 2. syntax ------------------------------------------------------------------------------


def _check_syntax(package: PluginPackage) -> StaticCheck:
    c = _Collector()
    parsed = []
    for path, source in _py_files(package):
        if len(source.encode()) > validation.MAX_FILE_BYTES:
            c.add("file_too_large", "not parsed: larger than the bundle file limit", path=path)
            continue
        try:
            ast.parse(source, filename=path, feature_version=(3, 12))
            parsed.append(path)
        except SyntaxError as exc:
            c.add("syntax_error", "invalid Python 3.12 syntax", path=path, line=exc.lineno)
        except (ValueError, RecursionError, MemoryError):
            c.add("syntax_error", "source cannot be parsed (null bytes or nesting)", path=path)
    if PROVENANCE_FILE in package.files:
        try:
            doc = json.loads(package.files[PROVENANCE_FILE])
            if not isinstance(doc, dict):
                c.add("bad_json", "PROVENANCE.json must be a JSON object", path=PROVENANCE_FILE)
        except ValueError:
            c.add("bad_json", "PROVENANCE.json is not JSON", path=PROVENANCE_FILE)
    return _check("syntax", c, parsed=parsed, feature_version="3.12")


# --- 3. ast_policy --------------------------------------------------------------------------


def _is_const_expr(node: ast.AST, depth: int = 0) -> bool:
    if depth > 50:
        return False
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_const_expr(e, depth + 1) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(k is None or _is_const_expr(k, depth + 1) for k in node.keys) and all(
            _is_const_expr(v, depth + 1) for v in node.values
        )
    if isinstance(node, (ast.Name, ast.Attribute)):
        return _dotted(node) is not None
    if isinstance(node, ast.UnaryOp):
        return _is_const_expr(node.operand, depth + 1)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow):
            return False  # 10 ** 10 ** 9 at import time
        return _is_const_expr(node.left, depth + 1) and _is_const_expr(node.right, depth + 1)
    if isinstance(node, ast.BoolOp):
        return all(_is_const_expr(v, depth + 1) for v in node.values)
    if isinstance(node, ast.Subscript):  # type aliases: dict[str, int]
        return _is_const_expr(node.value, depth + 1) and _is_const_expr(node.slice, depth + 1)
    if isinstance(node, ast.Lambda):  # the body runs later (walked separately); defaults now
        a = node.args
        return all(
            _is_const_expr(d, depth + 1)
            for d in [*a.defaults, *(k for k in a.kw_defaults if k is not None)]
        )
    if isinstance(node, ast.Call):
        name = _dotted(node.func)
        return (
            name in _CONST_CALLS
            and all(_is_const_expr(a, depth + 1) for a in node.args)
            and all(_is_const_expr(k.value, depth + 1) for k in node.keywords)
        )
    return False


def _decorator_ok(node: ast.expr, props: frozenset[str] = frozenset()) -> bool:
    if isinstance(node, ast.Call):
        return _dotted(node.func) in _DECORATORS and all(
            _is_const_expr(a) for a in [*node.args, *(k.value for k in node.keywords)]
        )
    name = _dotted(node)
    if name in _DECORATORS:
        return True
    # @x.setter / @x.getter / @x.deleter on a property defined earlier in the same class
    return (
        isinstance(node, ast.Attribute)
        and node.attr in ("setter", "getter", "deleter")
        and isinstance(node.value, ast.Name)
        and node.value.id in props
    )


def _is_main_guard(node: ast.If) -> bool:
    t = node.test
    return (
        isinstance(t, ast.Compare)
        and isinstance(t.left, ast.Name)
        and t.left.id == "__name__"
        and len(t.ops) == 1
        and isinstance(t.ops[0], ast.Eq)
        and len(t.comparators) == 1
        and isinstance(t.comparators[0], ast.Constant)
        and t.comparators[0].value == "__main__"
    )


def _check_defs(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    c: _Collector,
    path: str,
    props: frozenset[str] = frozenset(),
) -> None:
    for d in node.decorator_list:
        if not _decorator_ok(d, props):
            c.add("decorator_not_allowed", "decorators run at import time", path, d.lineno)
    if isinstance(node, ast.ClassDef):
        for b in node.bases:
            if _dotted(b) is None and not (isinstance(b, ast.Subscript) and _is_const_expr(b)):
                c.add("computed_base_class", "base classes are names", path, node.lineno)
        for k in node.keywords:
            c.add(
                "class_keyword", f"class keyword {_short(k.arg, 40)} not allowed", path, node.lineno
            )
        _check_body(node.body, c, path, in_class=True)
    else:
        a = node.args
        defaults = [*a.defaults, *(d for d in a.kw_defaults if d is not None)]
        for d in defaults:
            if not _is_const_expr(d):
                c.add("default_side_effect", "default values are constants", path, node.lineno)
        annotations = [
            x.annotation
            for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
            if x is not None and x.annotation is not None
        ]
        if any(not _is_const_expr(x) for x in annotations):
            c.add("annotation_side_effect", "annotations are names or literals", path, node.lineno)
        if node.returns is not None and not _is_const_expr(node.returns):
            c.add("annotation_side_effect", "annotations are names or literals", path, node.lineno)


def _check_body(body: list[ast.stmt], c: _Collector, path: str, *, in_class: bool) -> None:
    """Module / class bodies: no statement that runs code at import time."""
    props: set[str] = set()  # @property names so far (a later @name.setter is allowed)
    for i, stmt in enumerate(body):
        line = stmt.lineno
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if i == 0 or isinstance(stmt.value.value, str):
                continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if in_class and stmt.name in _DENIED_DUNDER_DEFS:
                c.add("dunder_def", f"defining {stmt.name} is not allowed", path, line)
            _check_defs(stmt, c, path, frozenset(props) if in_class else frozenset())
            if in_class and any(_dotted(d) == "property" for d in stmt.decorator_list):
                props.add(stmt.name)
            continue
        if isinstance(stmt, ast.Assign):
            if all(isinstance(t, (ast.Name, ast.Tuple)) for t in stmt.targets) and _is_const_expr(
                stmt.value
            ):
                continue
        if isinstance(stmt, ast.AnnAssign):
            if (
                isinstance(stmt.target, ast.Name)
                and _is_const_expr(stmt.annotation)
                and (stmt.value is None or _is_const_expr(stmt.value))
            ):
                continue
        if not in_class and isinstance(stmt, ast.If) and _is_main_guard(stmt):
            continue
        c.add(
            "import_time_side_effect",
            f"top-level {type(stmt).__name__} runs code at import time",
            path,
            line,
        )


def _scan_policy(path: str, tree: ast.Module, c: _Collector) -> None:
    docstrings = _docstring_nodes(tree)
    _check_body(tree.body, c, path, in_class=False)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            attr = node.attr
            base = node.value
            if attr.startswith("__") and attr not in _ALLOWED_DUNDER_ATTRS:
                c.add("dunder_attribute", f"attribute {_short(attr, 40)}", path, node.lineno)
            elif (
                attr.startswith("_")
                and not attr.startswith("__")
                and not (isinstance(base, ast.Name) and base.id in ("self", "cls"))
            ):
                c.add("private_attribute", f"attribute {_short(attr, 40)}", path, node.lineno)
            if attr in _FRAME_ATTRS:
                c.add("reflection", f"attribute {attr}", path, node.lineno)
            if attr in _TRADING_NAMES:
                c.add("trading_call", f"attribute {attr}", path, node.lineno)
            if attr in ("format", "format_map") and not (
                isinstance(base, ast.Constant) and isinstance(base.value, str)
            ):  # str.format aliased or on a computed template reads attributes by name
                c.add("computed_format", f"{attr} outside a literal template", path, node.lineno)
        elif isinstance(node, ast.Match):
            # Class patterns read attributes by keyword (case object(__globals__=g)).
            c.add("match_statement", "match statements are not allowed", path, node.lineno)
        elif isinstance(node, ast.Name):
            ident = node.id
            if ident.startswith("__") and ident.endswith("__"):
                ok = ident == "__name__" and isinstance(node.ctx, ast.Load)
                ok = ok or (isinstance(node.ctx, ast.Store) and ident in _ALLOWED_DUNDER_STORES)
                if not ok:
                    c.add("dunder_name", f"name {_short(ident, 40)}", path, node.lineno)
            if ident in _EXTRA_BANNED_NAMES and not isinstance(node.ctx, ast.Store):
                c.add("banned_name", f"name {ident}", path, node.lineno)
            if ident in _FRAME_ATTRS and not isinstance(node.ctx, ast.Store):
                c.add("reflection", f"name {ident}", path, node.lineno)
            if ident in _TRADING_NAMES:
                c.add("trading_call", f"name {ident}", path, node.lineno)
        elif isinstance(node, ast.Call):
            fn = node.func
            fname = _dotted(fn)
            if fname == "type" and len(node.args) == 3:
                c.add("type_creation", "type(name, bases, namespace)", path, node.lineno)
            if fname == "hasattr":
                arg = node.args[1] if len(node.args) > 1 else None
                literal = isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                if not literal or str(arg.value).startswith("_"):  # type: ignore[union-attr]
                    c.add(
                        "computed_attribute_name", "hasattr with a computed name", path, node.lineno
                    )
            if isinstance(fn, ast.Attribute) and fn.attr in ("format", "format_map"):
                tmpl = fn.value
                if (
                    isinstance(tmpl, ast.Constant)
                    and isinstance(tmpl.value, str)
                    and (_FORMAT_FIELD_ATTR.search(tmpl.value))
                ):
                    c.add(
                        "format_attribute", "format field with attribute/index", path, node.lineno
                    )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings:
                continue
            for m in _DUNDER_IN_STRING.finditer(node.value):
                if m.group(0) != "__main__":
                    c.add("dunder_string", "string literal names a dunder", path, node.lineno)
                    break
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.level:
                continue
            mods = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            for mod in mods:
                if mod.split(".")[0] in DENIED_MODULES:
                    c.add("denied_module", f"import {_short(mod, 60)}", path, node.lineno)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            c.add("global_state", f"{type(node).__name__.lower()} statement", path, node.lineno)


def _check_entrypoint(tree: ast.Module, c: _Collector) -> None:
    fn = next(
        (
            s
            for s in tree.body
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == "run"
        ),
        None,
    )
    if fn is None:
        c.add("entrypoint_missing", "plugin.py must define run(input, config)", PLUGIN_FILE)
        return
    if isinstance(fn, ast.AsyncFunctionDef):
        c.add("entrypoint_async", "run must be a plain function", PLUGIN_FILE, fn.lineno)
        return
    a = fn.args
    positional = [*a.posonlyargs, *a.args]
    required = len(positional) - len(a.defaults)
    if len(positional) < 2 and a.vararg is None:
        c.add("entrypoint_signature", "run takes (input, config)", PLUGIN_FILE, fn.lineno)
    elif required > 2:
        c.add(
            "entrypoint_signature", "run requires more than (input, config)", PLUGIN_FILE, fn.lineno
        )
    if any(d is None for d in a.kw_defaults):
        c.add(
            "entrypoint_signature",
            "run has required keyword-only parameters",
            PLUGIN_FILE,
            fn.lineno,
        )
    if sum(1 for s in tree.body if getattr(s, "name", None) == "run") > 1:
        c.add("entrypoint_redefined", "run is defined more than once", PLUGIN_FILE, fn.lineno)


def _check_ast_policy(package: PluginPackage) -> StaticCheck:
    c = _Collector()
    manifest = package.manifest if isinstance(package.manifest, Mapping) else {}
    network = manifest.get("network") == "allowlist"
    scratch = manifest.get("filesystem") == "scratch"
    local = _local_modules(package)
    base_findings = 0
    for path, source in _py_files(package):
        enc = _foreign_coding(source)
        if enc is not None:
            c.add("coding_cookie", f"source encoding {_short(enc, 30)}: only UTF-8", path, 1)
            continue
        tree = _parse(path, source)
        if tree is None:
            c.add("unparsed", "file could not be parsed (see syntax)", path)
            continue
        # The Phase 3 bundle scan, as is.
        r = validation.scan_source(
            path, source, network=network, scratch=scratch, local_modules=local
        )
        for f in r.findings:
            base_findings += 1
            c.add(f"scan:{_short(f['rule'], 60)}", "Phase 3 bundle policy", path, f.get("line"))
        _scan_policy(path, tree, c)
        if path == PLUGIN_FILE:
            _check_entrypoint(tree, c)
    return _check("ast_policy", c, phase3_findings=base_findings, defense_in_depth=True)


# --- 4. imports -----------------------------------------------------------------------------


def _module_verdict(name: str) -> tuple[str, str]:
    """Why a module that is not on the allowlist is refused (code, message)."""
    top = name.split(".")[0]
    reason = DENIED_MODULES.get(name) or DENIED_MODULES.get(top)
    if reason is None and (top in validation.BANNED_MODULES or name in validation.BANNED_MODULES):
        reason = "refused by the Phase 3 bundle policy"
    if reason is None and top in validation.NETWORK_MODULES:
        reason = "network"
    if reason is not None:
        return "import_denied", f"{_short(name, 60)}: {reason}"
    return "import_not_allowed", f"{_short(name, 60)} is not on the stdlib allowlist"


def _check_imports(package: PluginPackage) -> StaticCheck:
    c = _Collector()
    seen: dict[str, list[str]] = {}
    local_files = {
        p.removesuffix(".py").replace("/", ".") for p in package.files if p.endswith(".py")
    }
    for path, source in _py_files(package):
        tree = _parse(path, source)
        if tree is None:
            c.add("unparsed", "file could not be parsed (see syntax)", path)
            continue
        is_test = path.startswith("tests/")
        allowed = ALLOWED_MODULES | TEST_EXTRA_MODULES if is_test else ALLOWED_MODULES
        names: list[tuple[str, int]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names += [(a.name, node.lineno) for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    target = node.module or ""
                    if target not in local_files:
                        c.add(
                            "relative_import",
                            "relative imports only of bundle modules",
                            path,
                            node.lineno,
                        )
                    continue
                mod = node.module or ""
                names.append((mod, node.lineno))
                # `from collections import abc` style submodules
                for a in node.names:
                    if f"{mod}.{a.name}" in DENIED_MODULES:
                        names.append((f"{mod}.{a.name}", node.lineno))
        for name, line in names:
            seen.setdefault(path, []).append(name)
            top = name.split(".")[0]
            if name in allowed or (top in allowed and _submodule_ok(name, allowed)):
                continue
            code, message = _module_verdict(name)
            c.add(code, message, path, line)
        if path == PLUGIN_FILE and any(n.split(".")[0] == "plugin" for n, _ in names):
            c.add("self_import", "plugin.py imports itself", path)
    return _check(
        "imports",
        c,
        allowlist=sorted(ALLOWED_MODULES),
        test_extras=sorted(TEST_EXTRA_MODULES),
        imported={p: sorted(set(v)) for p, v in sorted(seen.items())},
    )


def _submodule_ok(name: str, allowed: frozenset[str]) -> bool:
    """`collections.abc` is allowed by name; other dotted names need an exact entry, so that
    e.g. `json.tool` or `unittest.mock` are not implied by their parent."""
    return name in allowed or "." not in name


# --- 5. dependencies ------------------------------------------------------------------------


def _check_dependencies(package: PluginPackage) -> StaticCheck:
    c = _Collector()
    deps = package.manifest.get("dependencies") if isinstance(package.manifest, Mapping) else None
    if deps:
        c.add("manifest_dependencies", "generated plugins declare no dependencies (Phase 4)")
    for n, raw in enumerate(package.lockfile.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if low.startswith(("--index-url", "-i ", "--extra-index-url", "--find-links", "-f ")):
            code = "dependency_index_override"
        elif low.startswith(("-e ", "--editable")):
            code = "dependency_editable"
        elif low.startswith(("-r ", "-c ", "--requirement", "--constraint")):
            code = "dependency_include"
        elif low.startswith("-"):
            code = "dependency_option"
        elif _DEP_URL.search(line) or " @ " in line:
            code = "dependency_url"
        elif _DEP_PIN.match(line):
            code = "dependency_pinned"
        else:
            code = "dependency_unpinned"
        c.add(code, "generated plugins have no third-party dependencies", "requirements.lock", n)
    return _check("dependencies", c, lockfile_empty=not package.lockfile.strip())


# --- 6. schemas -----------------------------------------------------------------------------


def _schema_walk(schema: Any, c: _Collector, label: str) -> None:
    budget = [MAX_SCHEMA_NODES]
    reported: set[str] = set()

    def once(code: str, msg: str) -> None:
        if code not in reported:
            reported.add(code)
            c.add(code, f"{label}: {msg}")

    def walk(node: Any, depth: int) -> None:
        budget[0] -= 1
        if budget[0] < 0:
            once("schema_too_complex", f"more than {MAX_SCHEMA_NODES} nodes")
            return
        if depth > MAX_SCHEMA_DEPTH:
            once("schema_too_complex", f"nested deeper than {MAX_SCHEMA_DEPTH}")
            return
        if isinstance(node, list):
            for v in node:
                walk(v, depth + 1)
            return
        if not isinstance(node, dict):
            return
        ref = node.get("$ref")
        if isinstance(ref, str) and not ref.startswith("#"):
            once("schema_remote_ref", "only local $ref")
        t = node.get("type")
        is_object = t == "object" or (isinstance(t, list) and "object" in t) or "properties" in node
        extra = node.get("additionalProperties")
        # Closed: additionalProperties false. A typed map (additionalProperties is a schema,
        # e.g. table rows keyed by column name) is accepted only with a maxProperties bound
        # and no declared properties; `true` or an absent value is open and refused.
        typed_map = (
            isinstance(extra, dict)
            and not node.get("properties")
            and isinstance(node.get("maxProperties"), int)
            and not isinstance(node.get("maxProperties"), bool)
            and node["maxProperties"] <= MAX_MAP_PROPERTIES
        )
        if is_object and extra is not False and not typed_map:
            once(
                "schema_not_closed",
                "every object has additionalProperties: false (or is a typed map with "
                f"maxProperties <= {MAX_MAP_PROPERTIES})",
            )
        for key, v in node.items():
            if key in ("enum", "const", "default", "examples"):
                continue  # data, not sub-schemas
            if key == "properties" and isinstance(v, dict):
                for sub in v.values():
                    walk(sub, depth + 1)
            else:
                walk(v, depth + 1)

    walk(schema, 0)


def _check_schemas(package: PluginPackage, spec: CapabilitySpec) -> StaticCheck:
    c = _Collector()
    manifest = package.manifest if isinstance(package.manifest, Mapping) else {}
    default_cfg = {"type": "object", "properties": {}, "additionalProperties": False}
    for key in ("input_schema", "output_schema", "config_schema"):
        schema = manifest.get(key, default_cfg if key == "config_schema" else None)
        if not isinstance(schema, dict):
            c.add("schema_missing", f"{key} is not an object")
            continue
        if schema.get("type") != "object":
            c.add("schema_not_object", f"{key}: the top level is type object")
        _schema_walk(schema, c, key)
        try:
            bounded_validator(schema)
        except UnsupportedPattern:
            c.add("schema_pattern_unsupported", f"{key}: a pattern is not RE2-compatible")
        except Exception as exc:  # jsonschema SchemaError and friends: no text echoed
            c.add("schema_invalid", f"{key}: not a valid JSON Schema ({type(exc).__name__})")
        if plugin_redact.canonical_json(schema) != plugin_redact.canonical_json(getattr(spec, key)):
            c.add("schema_spec_mismatch", f"{key} differs from the spec")
    return _check("schemas", c, max_depth=MAX_SCHEMA_DEPTH, max_nodes=MAX_SCHEMA_NODES)


# --- 7. secrets -----------------------------------------------------------------------------


def _entropy(s: str) -> float:
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum(k / n * math.log2(k / n) for k in counts.values())


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _scan_text(
    path: str, text: str, c: _Collector, *, prose: bool, found: set[tuple[str, int, str]]
) -> None:
    patterns = list(_SECRET_PATTERNS)
    if prose:
        patterns.append(("credential_assignment", _KEY_VALUE_PATTERN))
    for name, pat in patterns:
        for m in pat.finditer(text):
            line = _line_of(text, m.start())
            key = (path, line, name)
            if key not in found:
                found.add(key)
                c.add("secret_detected", f"pattern {name}", path, line)
            break  # one finding per pattern per file is enough to fail


def _scan_code_secrets(
    path: str, tree: ast.Module, c: _Collector, found: set[tuple[str, int, str]], *, weak: bool
) -> None:
    def flag(name: str, line: int) -> None:
        key = (path, line, name)
        if key not in found:
            found.add(key)
            c.add("secret_detected", f"pattern {name}", path, line)

    def sensitive(name: str | None) -> bool:
        return bool(name) and plugin_redact.sensitive_key(str(name), "data")

    def str_value(node: ast.AST | None) -> bool:
        return (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) >= 4
        )

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                name = t.id if isinstance(t, ast.Name) else getattr(t, "attr", None)
                if sensitive(name) and str_value(node.value):
                    flag("hardcoded_credential", node.lineno)
        elif isinstance(node, ast.keyword):
            if sensitive(node.arg) and str_value(node.value):
                flag("hardcoded_credential", getattr(node.value, "lineno", 0))
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    if sensitive(k.value) and str_value(v):
                        flag("hardcoded_credential", node.lineno)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            s = node.value
            if _KEY_VALUE_PATTERN.search(s):
                flag("credential_assignment", node.lineno)
            if weak:
                for name, pat in _WEAK_SECRET_PATTERNS:
                    if pat.search(s):
                        flag(name, node.lineno)
                if (
                    len(s) >= ENTROPY_MIN_CHARS
                    and _TOKENISH.match(s)
                    and _entropy(s) >= ENTROPY_MIN_BITS
                ):
                    flag("high_entropy_string", node.lineno)


def _strings(value: Any, out: list[str], depth: int = 0) -> None:
    if depth > 64:
        return
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            out.append(str(k))
            _strings(v, out, depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _strings(v, out, depth + 1)


def _check_secrets(package: PluginPackage) -> StaticCheck:
    c = _Collector()
    found: set[tuple[str, int, str]] = set()
    for path, text in sorted(package.files.items()):
        is_py = path.endswith(".py")
        _scan_text(path, text, c, prose=not is_py, found=found)
        if is_py:
            tree = _parse(path, text)
            if tree is not None:
                _scan_code_secrets(path, tree, c, found, weak=path == PLUGIN_FILE)
    strings: list[str] = []
    _strings(package.manifest, strings)
    _scan_text("manifest", "\n".join(strings), c, prose=True, found=found)
    if package.lockfile:
        _scan_text("requirements.lock", package.lockfile, c, prose=True, found=found)
    return _check("secrets", c, values_reported=False)


# --- 8. permissions -------------------------------------------------------------------------


def _check_permissions(package: PluginPackage, spec: CapabilitySpec) -> StaticCheck:
    c = _Collector()
    m = package.manifest if isinstance(package.manifest, Mapping) else {}

    def as_set(v: Any) -> set[str]:
        return {str(x) for x in v} if isinstance(v, (list, tuple)) else ({str(v)} if v else set())

    for key, allowed in (
        ("permissions", set(spec.permissions)),
        ("secret_refs", set()),
        ("network_hosts", set()),
    ):
        extra = as_set(m.get(key)) - allowed
        if extra:
            c.add("permission_escalation", f"{key}: {len(extra)} entries beyond the spec")
    for key, want in (
        ("network", spec.network),
        ("filesystem", spec.filesystem),
        ("side_effect", spec.side_effect),
    ):
        if str(m.get(key, "none")) != want:
            c.add("permission_escalation", f"{key} beyond the spec ({want})")
    if m.get("ai_usage", "none") != "none":
        c.add("permission_escalation", "ai_usage beyond the spec (none)")
    return _check("permissions", c, spec_permissions=sorted(spec.permissions))


# --- 9. resources ---------------------------------------------------------------------------


def _check_resources(
    package: PluginPackage, spec: CapabilitySpec, settings: BuilderSettings
) -> StaticCheck:
    c = _Collector()
    m = package.manifest if isinstance(package.manifest, Mapping) else {}
    lim = spec.limits
    defaults = validation.Manifest.model_fields
    for key, spec_value, cap in (
        ("timeout_seconds", lim.timeout_seconds, CAP_TIMEOUT_SECONDS),
        ("memory_mb", lim.memory_mb, CAP_MEMORY_MB),
        ("cpu_seconds", lim.cpu_seconds, CAP_CPU_SECONDS),
        ("max_output_bytes", lim.max_output_bytes, CAP_MAX_OUTPUT_BYTES),
        ("max_input_bytes", lim.max_input_bytes, CAP_MAX_INPUT_BYTES),
    ):
        value = m.get(key, defaults[key].default)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            c.add("limit_invalid", f"{key} must be a positive integer")
            continue
        if value > cap:
            c.add("limit_exceeds_cap", f"{key} {value} > cap {cap}")
        if value > spec_value:
            c.add("limit_exceeds_spec", f"{key} {value} > spec {spec_value}")
    files = package.files
    if len(files) > settings.BUILDER_GENERATED_MAX_FILES:
        c.add("too_many_files", f"{len(files)} > {settings.BUILDER_GENERATED_MAX_FILES}")
    total_lines = 0
    for path, text in sorted(files.items()):
        size = len(text.encode())
        if size > settings.BUILDER_GENERATED_MAX_FILE_BYTES:
            c.add(
                "file_too_large",
                f"{size} > {settings.BUILDER_GENERATED_MAX_FILE_BYTES} bytes",
                path,
            )
        total_lines += text.count("\n") + 1
    if total_lines > settings.BUILDER_GENERATED_MAX_LINES:
        c.add("too_many_lines", f"{total_lines} > {settings.BUILDER_GENERATED_MAX_LINES}")
    if package.bundle_bytes > validation.MAX_BUNDLE_BYTES:
        c.add("bundle_too_large", f"bundle > {validation.MAX_BUNDLE_BYTES} bytes")
    return _check(
        "resources",
        c,
        caps={
            "timeout_seconds": CAP_TIMEOUT_SECONDS,
            "memory_mb": CAP_MEMORY_MB,
            "cpu_seconds": CAP_CPU_SECONDS,
            "max_output_bytes": CAP_MAX_OUTPUT_BYTES,
            "max_input_bytes": CAP_MAX_INPUT_BYTES,
        },
        files=len(files),
        lines=total_lines,
    )


# --- 10. integrity --------------------------------------------------------------------------


def _check_integrity(
    package: PluginPackage,
    bundle_bytes: bytes | None,
    stored_manifest: Mapping[str, Any] | None,
) -> StaticCheck:
    c = _Collector()
    detail: dict[str, Any] = {}
    try:
        b = validation.build_bundle(package.manifest, package.files, package.lockfile)
    except validation.BundleError as exc:
        c.add("bundle_invalid", f"the bundle cannot be built ({exc.code})")
        return _check("integrity", c)
    data = b.to_bytes()
    actual = hashlib.sha256(data).hexdigest()
    detail.update(rebuilt_sha256=actual, files=b.file_digests())
    if actual != package.bundle_sha256:
        c.add("bundle_sha256_mismatch", "the files, manifest or lockfile changed after hashing")
    if len(data) != package.bundle_bytes:
        c.add("bundle_size_mismatch", "bundle_bytes differs from the rebuilt bundle")
    if bundle_bytes is not None:
        if hashlib.sha256(bundle_bytes).hexdigest() != package.bundle_sha256:
            c.add(
                "stored_bundle_sha256_mismatch", "the stored bundle does not hash to bundle_sha256"
            )
        try:
            sb = validation.parse_bundle(bundle_bytes)
            if (
                dict(sb.files) != dict(package.files)
                or sb.lockfile != b.lockfile
                or sb.manifest.model_dump(mode="json") != b.manifest.model_dump(mode="json")
            ):
                c.add("bundle_content_mismatch", "the stored bundle differs from the package")
        except validation.BundleError as exc:
            c.add("stored_bundle_invalid", f"the stored bundle cannot be read ({exc.code})")
    if stored_manifest is not None:
        want = b.stored_manifest()
        for key in ("format", "plugin", "entrypoint", "files", "lockfile_sha256"):
            if stored_manifest.get(key) != want.get(key):
                c.add("stored_manifest_mismatch", f"stored manifest {key} differs")
    if PROVENANCE_FILE in package.files:
        try:
            doc = json.loads(package.files[PROVENANCE_FILE])
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            prov = package.provenance.model_dump(mode="json")
            for k, v in doc.items():
                if k in prov and prov[k] != v:
                    c.add("provenance_mismatch", f"PROVENANCE.json {_short(k, 40)} differs")
                elif k not in prov:
                    c.add("provenance_unknown_field", "PROVENANCE.json has an unknown field")
    return _check("integrity", c, **detail)


# --- 11. tests_spec -------------------------------------------------------------------------

_NEGATIVE_WORDS = ("negative", "invalid")
_SECURITY_WORDS = ("security", "malicious")


def _validate_against(schema: Any, value: Any) -> bool | None:
    """True/False = valid/invalid; None = the schema itself is unusable."""
    try:
        v = bounded_validator(schema)
        return not any(True for _ in v.iter_errors(value))
    except Exception:
        return None


def _check_tests_spec(package: PluginPackage, spec: CapabilitySpec) -> StaticCheck:
    c = _Collector()
    try:
        m = validation.Manifest.model_validate(package.manifest)
    except ValidationError:
        c.add("invalid_manifest", "declared tests cannot be read")
        return _check("tests_spec", c)
    tests = {t.name: t for t in m.tests}
    if len(tests) != len(m.tests):
        c.add("duplicate_test", "declared test names are unique")
    for ex in spec.examples:
        t = tests.get(ex.name)
        if t is None:
            c.add("example_not_covered", f"spec example {ex.name} has no declared test")
            continue
        if t.input != ex.input or t.config != ex.config or t.expect_error != ex.expect_error:
            c.add("example_mismatch", f"declared test {ex.name} differs from the spec example")
        if ex.expect is not None:
            if t.expect is None or any(
                k not in t.expect or t.expect[k] != v for k, v in ex.expect.items()
            ):
                c.add(
                    "example_mismatch",
                    f"declared test {ex.name} does not expect the example output",
                )
    positives = [t for t in m.tests if t.expect_error is None]
    negatives = [t for t in m.tests if t.expect_error is not None]
    if not positives:
        c.add("no_positive_test", "at least one declared test expects success")
    if not negatives:
        c.add("no_negative_test", "at least one declared test expects an error")
    for t in m.tests:
        if _validate_against(m.config_schema, t.config) is False:
            c.add("test_config_invalid", f"test {t.name}: config does not match config_schema")
        # Negative cases may deliberately send schema-invalid input; positive ones may not.
        if t.expect_error is None and _validate_against(m.input_schema, t.input) is False:
            c.add("test_input_invalid", f"test {t.name}: input does not match input_schema")
        if t.expect is not None and _validate_against(m.output_schema, t.expect) is False:
            c.add("test_expect_invalid", f"test {t.name}: expect does not match output_schema")

    source = package.files.get(TEST_FILE)
    test_names: list[str] = []
    if source is None:
        c.add("test_file_missing", f"{TEST_FILE} is required", TEST_FILE)
    else:
        tree = _parse(TEST_FILE, source)
        if tree is None:
            c.add("test_file_unparsed", "the test file does not parse", TEST_FILE)
        else:
            test_names = [
                n.name
                for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name.startswith("test")
            ]
            imports_plugin = False
            for n in ast.walk(tree):
                mods: list[str] = []
                if isinstance(n, ast.Import):
                    mods = [a.name for a in n.names]
                elif isinstance(n, ast.ImportFrom) and not n.level:
                    mods = [n.module or ""]
                for mod in mods:
                    if mod.split(".")[0] == "plugin":
                        imports_plugin = True
                    elif mod not in ALLOWED_MODULES | TEST_EXTRA_MODULES:
                        c.add(
                            "test_import_not_allowed",
                            _short(mod, 60),
                            TEST_FILE,
                            getattr(n, "lineno", None),
                        )
            if not imports_plugin:
                c.add("test_does_not_import_plugin", "the test file imports plugin", TEST_FILE)
            if len(test_names) < 3:
                c.add("too_few_tests", "at least 3 test functions", TEST_FILE)
            if not any(w in n for n in test_names for w in _NEGATIVE_WORDS):
                c.add(
                    "no_negative_test_function", "a test named *negative* or *invalid*", TEST_FILE
                )
            if not any(w in n for n in test_names for w in _SECURITY_WORDS):
                c.add(
                    "no_security_test_function", "a test named *security* or *malicious*", TEST_FILE
                )
    return _check(
        "tests_spec",
        c,
        declared=sorted(tests),
        positive=len(positives),
        negative=len(negatives),
        test_functions=sorted(test_names),
        naming_rule="tests/test_plugin.py: >= 3 test* functions; one name contains "
        "'negative' or 'invalid'; one contains 'security' or 'malicious'",
        executed=False,
    )


# --- 12. workflow_compile -------------------------------------------------------------------

WorkflowCheck = Callable[[PluginPackage, CapabilitySpec], CompileReport]


def _check_workflow_compile(
    package: PluginPackage, spec: CapabilitySpec, workflow_check: WorkflowCheck | None
) -> StaticCheck:
    detail: dict[str, Any] = {"boundary": BOUNDARY, "reason": WORKFLOW_COMPILE_REASON}
    if workflow_check is None:
        return StaticCheck(name="workflow_compile", status=CheckStatus.blocked, detail=detail)
    report = workflow_check(package, spec)
    if not report.ok:
        problems = [
            StaticProblem(code=f"compile:{_short(p.code, 60)}", message=_short(p.message, 200))
            for p in report.problems[:50]
        ] or [StaticProblem(code="compile_failed", message="the workflow does not compile")]
        return StaticCheck(
            name="workflow_compile", status=CheckStatus.failed, problems=problems, detail=detail
        )
    # A draft never compiles into a runnable workflow: a clean compile is still not a pass.
    detail["compiled_blocked_steps"] = list(report.blocked_steps)
    return StaticCheck(name="workflow_compile", status=CheckStatus.blocked, detail=detail)


# --- report ---------------------------------------------------------------------------------


def _report_body(report: StaticReport) -> dict[str, Any]:
    body = report.model_dump(mode="json")
    body.pop("digest", None)
    return body


def _passed(checks: Iterable[StaticCheck]) -> bool:
    checks = list(checks)
    return not any(c.status == CheckStatus.failed for c in checks) and all(
        c.status == CheckStatus.passed for c in checks if c.status != CheckStatus.blocked
    )


def _internal_error(name: str, exc: BaseException) -> StaticCheck:
    return StaticCheck(
        name=name,
        status=CheckStatus.failed,
        problems=[
            StaticProblem(code="internal_error", message=f"check failed ({type(exc).__name__})")
        ],
        detail={"boundary": BOUNDARY},
    )


def validate_package(
    package: PluginPackage,
    spec: CapabilitySpec,
    *,
    settings: BuilderSettings,
    builtin_ids: frozenset[str] = frozenset(),
    bundle_bytes: bytes | None = None,
    stored_manifest: Mapping[str, Any] | None = None,
    workflow_check: WorkflowCheck | None = None,
) -> StaticReport:
    """Every check of STATIC_CHECKS, in order, even after a failure (complete evidence).
    Pure; never raises; never imports or runs the package."""
    runners: dict[str, Callable[[], StaticCheck]] = {
        "manifest": lambda: _check_manifest(package, spec, settings, builtin_ids),
        "syntax": lambda: _check_syntax(package),
        "ast_policy": lambda: _check_ast_policy(package),
        "imports": lambda: _check_imports(package),
        "dependencies": lambda: _check_dependencies(package),
        "schemas": lambda: _check_schemas(package, spec),
        "secrets": lambda: _check_secrets(package),
        "permissions": lambda: _check_permissions(package, spec),
        "resources": lambda: _check_resources(package, spec, settings),
        "integrity": lambda: _check_integrity(package, bundle_bytes, stored_manifest),
        "tests_spec": lambda: _check_tests_spec(package, spec),
        "workflow_compile": lambda: _check_workflow_compile(package, spec, workflow_check),
    }
    checks: list[StaticCheck] = []
    for name in STATIC_CHECKS:
        try:
            result = runners[name]()
            if result.name != name:
                raise ValueError("check name")
        except Exception as exc:  # never raise: fail closed
            result = _internal_error(name, exc)
        checks.append(result)
    try:
        sha = str(package.bundle_sha256)
    except Exception:
        sha = ""
    report = StaticReport(
        version=STATIC_VALIDATION_VERSION,
        bundle_sha256=sha,
        checks=checks,
        passed=_passed(checks),
        executable_tests="blocked",
        executable_tests_reason=EXECUTABLE_TESTS_REASON,
        digest="",
    )
    report.digest = plugin_redact.digest(_report_body(report))
    return report


def verify_report(report: StaticReport) -> bool:
    """The digest matches the content and the verdict follows from the checks (detects an
    edited report). A digest is not a signature: to trust a stored report, re-run
    validate_package on the stored package (or check report_matches + re-run)."""
    try:
        if report.digest != plugin_redact.digest(_report_body(report)):
            return False
        if report.version != STATIC_VALIDATION_VERSION:
            return False
        if tuple(c.name for c in report.checks) != STATIC_CHECKS:
            return False
        if report.passed != _passed(report.checks):
            return False
        if report.executable_tests == "not_required":
            return False  # generated plugins always need executable tests
        wf = report.checks[-1]
        return wf.status != CheckStatus.passed
    except Exception:
        return False


def report_matches(report: StaticReport, package: PluginPackage) -> bool:
    """The report is about this package (same bundle sha256)."""
    try:
        return bool(report.bundle_sha256) and report.bundle_sha256 == package.bundle_sha256
    except Exception:
        return False


__all__ = [
    "ALLOWED_MODULES",
    "DENIED_MODULES",
    "EXECUTABLE_TESTS_REASON",
    "TEST_EXTRA_MODULES",
    "WORKFLOW_COMPILE_REASON",
    "report_matches",
    "validate_package",
    "verify_report",
]
