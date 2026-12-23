"""Closure checksums of built-in plugin handlers (Phase 3, P2-D1; PHASE_3_CONTRACTS.md 2).

The Phase 2 `checksum` (contract.source_checksum) covers a handler's own source, its schemas
and its declared fields, but not the helpers it calls. The *closure checksum* closes that
gap: sha256 over

* the source bytes of the handler's module and of every repository module (`app.*`) it
  imports, transitively (an AST scan: `import x`, `from x import y`, also inside functions;
  imports under `if TYPE_CHECKING:` never run and are not followed);
* the exact version (importlib.metadata) of every third-party distribution those modules
  import, and the Python `major.minor` for the standard library.

It is deterministic: the modules are hashed by dotted name in sorted order, file bytes are
read as stored, and nothing depends on import order, timestamps or paths.

Enforcement (app/plugins/registry.py):

* `app/plugins/catalogue.lock.json` (committed) lists each built-in plugin version's closure.
  `tests/test_policy_closure.py` fails when a helper change alters a closure without a new
  plugin version and a lock update (`python -m app.plugins.closure --write`): version
  immutability is enforced before merge.
* catalogue sync records `closure_checksum` once (NULL -> value; the DB trigger refuses any
  later change). The recorded value is the *code* checksum (modules only, Closure.
  code_checksum). A later code mismatch under a published version makes that version
  non-executable (`integrity_mismatch`) and logs `plugin_version_conflict`. Dependency drift
  (other third-party/Python versions than the lock) is logged as `plugin_dependency_drift`
  and fails CI's `--check-distributions`, but never disables a version: the recorded value
  is immutable, so a refusal would take every built-in down on an image rebuild.

Nothing here imports a module named by data: modules are located with
`importlib.util.find_spec` and read from disk, never executed.
"""

from __future__ import annotations

import argparse
import ast
import functools
import hashlib
import importlib.metadata
import importlib.util
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.plugins.contract import PluginSpec

REPO_PACKAGE = "app"
LOCK_PATH = Path(__file__).with_name("catalogue.lock.json")
LOCK_FORMAT = "aureon.plugin-closure-lock.v1"
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
ABSENT = "absent"  # a third-party module whose distribution is not installed


class ClosureError(Exception):
    """A closure that cannot be computed (a repository module without a source file)."""


@dataclass(frozen=True, slots=True)
class Closure:
    root: str  # the handler's module
    modules: Mapping[str, str]  # dotted name -> sha256 of the source bytes
    distributions: Mapping[str, str]  # distribution -> version (or "absent")
    python: str = PYTHON

    @property
    def checksum(self) -> str:
        return closure_digest(self.modules, self.distributions, self.python)

    @property
    def code_checksum(self) -> str:
        """The repository code alone (module set and bytes). This is the value recorded
        immutably in `plugins.plugin_versions.closure_checksum`: a third-party or Python
        upgrade is dependency drift (logged, `--check-distributions` in CI), not a code
        change, so an image rebuild cannot make every built-in non-executable."""
        return code_digest(self.modules)

    def as_lock_entry(self) -> dict[str, Any]:
        return {
            "closure_checksum": self.checksum,
            "code_checksum": self.code_checksum,
            "root": self.root,
            "modules": dict(sorted(self.modules.items())),
            "distributions": dict(sorted(self.distributions.items())),
        }


def closure_digest(
    modules: Mapping[str, str], distributions: Mapping[str, str], python: str = PYTHON
) -> str:
    doc = {
        "modules": dict(sorted(modules.items())),
        "distributions": dict(sorted(distributions.items())),
        "python": python,
    }
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def code_digest(modules: Mapping[str, str]) -> str:
    """sha256 over the closure's repository modules only (see Closure.code_checksum)."""
    doc = {"modules": dict(sorted(modules.items()))}
    return hashlib.sha256(
        b"code:" + json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


# --- module scan -------------------------------------------------------------------------------


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _resolve_relative(module: str, is_package: bool, level: int, name: str | None) -> str:
    base = module.split(".") if is_package else module.split(".")[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    return ".".join([*base, name] if name else base)


def _import_nodes(tree: ast.Module, *, module_level_only: bool) -> list[ast.stmt]:
    """The import statements of `tree`, skipping `if TYPE_CHECKING:` bodies and, with
    `module_level_only`, everything inside functions (what runs when the module is
    imported, as opposed to what runs when its functions are called)."""
    out: list[ast.stmt] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import | ast.ImportFrom):
            out.append(node)
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            stack.extend(node.orelse)
            continue
        if module_level_only and isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
        ):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return out


def imported_names(
    source: bytes, module: str, *, is_package: bool, module_level_only: bool = False
) -> set[str]:
    """Every absolute module name `source` imports (`from a import b` yields `a` and `a.b`,
    because `b` may be a submodule). Imports under `if TYPE_CHECKING:` are skipped; with
    `module_level_only`, so are imports inside functions."""
    out: set[str] = set()
    for node in _import_nodes(ast.parse(source), module_level_only=module_level_only):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _resolve_relative(module, is_package, node.level, node.module)
            else:
                base = node.module or ""
            if not base:
                continue
            subs = [f"{base}.{a.name}" for a in node.names if a.name != "*"]
            out.update(subs)
            # `from pkg import mod` uses only `pkg`'s import-time code (it is reached as the
            # parent of `mod`); `pkg` is followed completely only when a name is not a
            # submodule of it.
            if not (subs and _is_repo(base) and all(_module_file(n) for n in subs)):
                out.add(base)
    return out


_REPO_ROOT = Path(__file__).resolve().parents[2]  # the directory that holds `app/`


@functools.cache
def _module_file(name: str) -> tuple[Path, bool] | None:
    """(source path, is_package) of a module, or None when `name` is not a module (e.g.
    `from app.x import SomeClass` yields the candidate `app.x.SomeClass`). Repository modules
    are located on disk under the repository root, never imported."""
    if _is_repo(name):
        base = _REPO_ROOT.joinpath(*name.split("."))
        if (base / "__init__.py").is_file():
            return base / "__init__.py", True
        if base.with_suffix(".py").is_file():
            return base.with_suffix(".py"), False
        if base.with_suffix(".so").exists() or base.with_suffix(".pyc").exists():
            raise ClosureError(f"repository module {name} has no Python source")
        return None
    # A root outside the repository (test plugins): already imported, or found by spec.
    file = getattr(sys.modules.get(name), "__file__", None)
    if file is None:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError, AttributeError):
            return None
        file = spec.origin if spec is not None else None
    if file is None or not str(file).endswith(".py"):
        return None
    path = Path(file)
    return path, path.name == "__init__.py"


def _import_time_digest(tree: ast.Module) -> str:
    """Digest of what a module runs when it is imported: the module with every function
    body replaced by `pass` (signatures, decorators and defaults run at import and stay)."""

    class _Strip(ast.NodeTransformer):
        def _strip(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
            node.body = [ast.Pass()]
            return node

        visit_FunctionDef = _strip
        visit_AsyncFunctionDef = _strip

    stripped = _Strip().visit(tree)
    return hashlib.sha256(b"import-time:" + ast.dump(stripped).encode()).hexdigest()


@functools.cache
def _module_digest_and_imports(
    name: str, module_level_only: bool = False
) -> tuple[str, frozenset[str]] | None:
    """(digest, imported names). Followed completely: sha256 of the source bytes. Reached
    only as a parent package: the import-time digest (function bodies never run)."""
    found = _module_file(name)
    if found is None:
        return None
    path, is_package = found
    data = path.read_bytes()
    names = imported_names(data, name, is_package=is_package, module_level_only=module_level_only)
    digest = (
        _import_time_digest(ast.parse(data))
        if module_level_only
        else (hashlib.sha256(data).hexdigest())
    )
    return digest, frozenset(names)


@functools.cache
def _top_level_distributions() -> dict[str, tuple[str, ...]]:
    return {
        k: tuple(sorted(set(v))) for k, v in importlib.metadata.packages_distributions().items()
    }


@functools.cache
def _distribution_versions(top_level: str) -> dict[str, str]:
    dists = _top_level_distributions().get(top_level, ())
    if not dists:
        return {f"module:{top_level}": ABSENT}
    out = {}
    for d in dists:
        try:
            out[d.lower()] = importlib.metadata.version(d)
        except importlib.metadata.PackageNotFoundError:
            out[d.lower()] = ABSENT
    return out


def _is_repo(name: str) -> bool:
    return name == REPO_PACKAGE or name.startswith(REPO_PACKAGE + ".")


@functools.cache
def compute_closure(root: str) -> Closure:
    """The closure of module `root` (a handler's `__module__`). Repository modules are
    followed transitively; every other import is pinned (stdlib by Python version,
    third-party by distribution version). The root itself may live outside `app` (tests).

    A module that is imported (by the root or by another module of the closure) is followed
    completely, function-local imports included. A package reached only as the parent of
    such a module runs just its module-level code on import, so only its module-level
    imports are followed (the library's `__init__` imports every library module inside
    `builtin_plugins()`; following that would put the whole library in every closure)."""
    seen: dict[str, str] = {}
    full: set[str] = set()
    dists: dict[str, str] = {}
    stdlib = sys.stdlib_module_names
    todo: list[tuple[str, bool]] = [(root, True)]
    while todo:
        name, follow_all = todo.pop()
        if name in full or (name in seen and not follow_all):
            continue
        got = _module_digest_and_imports(name, not follow_all)
        if got is None:
            if name == root:
                raise ClosureError(f"handler module {root} has no source")
            continue
        digest, imports = got
        seen[name] = digest if follow_all else "init:" + digest
        if follow_all:
            full.add(name)
        # The parent packages of a repository module run on import too (their __init__).
        parts = name.split(".")
        if _is_repo(name):
            todo.extend((".".join(parts[:i]), False) for i in range(1, len(parts)))
        for imp in sorted(imports):
            top = imp.split(".")[0]
            if _is_repo(imp):
                todo.append((imp, True))
            elif top in stdlib or top == "__future__":
                continue
            else:  # third-party: pinned by the distribution(s) providing the top level
                dists.update(_distribution_versions(top))
    return Closure(root=root, modules=seen, distributions=dists)


def closure_for_spec(spec: PluginSpec) -> Closure | None:
    """The closure of a spec's in-process handler (None for describe-only specs)."""
    if spec.handler is None:
        return None
    module = getattr(spec.handler, "__module__", None)
    if not module:
        raise ClosureError(f"{spec.ref}: handler has no module")
    return compute_closure(module)


@functools.lru_cache(maxsize=512)
def _cached_checksum(module: str) -> str:
    return compute_closure(module).code_checksum


def closure_checksum(spec: PluginSpec) -> str | None:
    """The current process's recorded-form closure checksum of `spec`: the code checksum
    (Closure.code_checksum), as stored in `plugin_versions.closure_checksum`. Cached per
    handler module."""
    if spec.handler is None:
        return None
    return _cached_checksum(spec.handler.__module__)


def clear_caches() -> None:
    """Forget cached module digests (tests that rewrite sources on disk)."""
    _module_file.cache_clear()
    _module_digest_and_imports.cache_clear()
    _cached_checksum.cache_clear()
    _top_level_distributions.cache_clear()
    _distribution_versions.cache_clear()
    compute_closure.cache_clear()


# --- the lock file -----------------------------------------------------------------------------


@dataclass
class LockCheck:
    """Differences between the built-in catalogue and the committed lock."""

    changed: list[str] = field(default_factory=list)  # same id@version, different closure
    missing: list[str] = field(default_factory=list)  # in the catalogue, not in the lock
    stale: list[str] = field(default_factory=list)  # in the lock, not in the catalogue

    @property
    def ok(self) -> bool:
        return not (self.changed or self.missing or self.stale)


def load_lock(path: Path = LOCK_PATH) -> dict[str, dict[str, Any]]:
    """`{plugin ref: lock entry}`; {} when the file is absent."""
    if not path.exists():
        return {}
    doc = json.loads(path.read_text())
    if doc.get("format") != LOCK_FORMAT:
        raise ClosureError(f"{path.name}: unknown lock format")
    plugins: dict[str, dict[str, Any]] = doc.get("plugins", {})
    return plugins


@functools.cache
def _lock_cached() -> dict[str, dict[str, Any]]:
    return load_lock()


def locked_entry(ref: str) -> dict[str, Any] | None:
    return _lock_cached().get(ref)


def lock_closure_checksum(entry: Mapping[str, Any]) -> str:
    """The closure checksum a lock entry records, recomputed from its own content (the
    recorded value must equal it, so a hand-edited lock is detected)."""
    return closure_digest(entry["modules"], entry["distributions"], entry.get("python", PYTHON))


def code_matches_lock(closure: Closure, entry: Mapping[str, Any]) -> bool:
    """Same repository code as the lock (module set and bytes), whatever the installed
    third-party versions are."""
    return dict(closure.modules) == dict(entry.get("modules", {}))


def build_lock(specs: Iterable[PluginSpec]) -> dict[str, Any]:
    plugins: dict[str, Any] = {}
    for spec in sorted(specs, key=lambda s: (s.plugin_id, s.version)):
        c = closure_for_spec(spec)
        if c is None:
            continue
        plugins[spec.ref] = {**c.as_lock_entry(), "python": c.python}
    return {"format": LOCK_FORMAT, "plugins": plugins}


def render_lock(doc: Mapping[str, Any]) -> str:
    return json.dumps(doc, indent=1, sort_keys=True) + "\n"


def check_lock(specs: Iterable[PluginSpec], lock: Mapping[str, Mapping[str, Any]]) -> LockCheck:
    """Compare the code of each built-in closure with the lock. Only repository code counts
    here (module digests): third-party versions are pinned per environment and checked at
    sync time against what was recorded."""
    out = LockCheck()
    refs: set[str] = set()
    for spec in specs:
        c = closure_for_spec(spec)
        if c is None:
            continue
        refs.add(spec.ref)
        entry = lock.get(spec.ref)
        if entry is None:
            out.missing.append(spec.ref)
        elif not code_matches_lock(c, entry):
            out.changed.append(spec.ref)
    out.stale = sorted(set(lock) - refs)
    out.changed.sort()
    out.missing.sort()
    return out


# --- pinned checksums for the workflow compiler -------------------------------------------------


@dataclass(frozen=True, slots=True)
class PinnedChecksums:
    ref: str
    checksum: str
    closure_checksum: str | None
    artifact_sha256: str | None
    lockfile_sha256: str | None
    verified: bool  # integrity re-checked now (closure recomputed / artifact re-hashed)
    problem: str | None = None  # integrity_mismatch | artifact_missing | not_registered

    def as_dict(self) -> dict[str, Any]:
        return {
            "checksum": self.checksum,
            "closure_checksum": self.closure_checksum,
            "artifact_sha256": self.artifact_sha256,
            "lockfile_sha256": self.lockfile_sha256,
            "verified": self.verified,
        }


async def pinned_checksums(db: AsyncSession, refs: Iterable[str]) -> dict[str, PinnedChecksums]:
    """For each exact `id@x.y.z`: the registered checksums, verified now.

    Built-ins: the stored closure checksum must equal this process's closure of the
    catalogue handler. Sandbox plugins: the stored artifact must re-hash to
    `artifact_sha256`. The workflow compiler (workstream B) stores `as_dict()` per pinned
    plugin in the plan and refuses any ref whose `verified` is False."""
    from sqlalchemy import select

    from app.models.plugins import PluginArtifact, PluginVersion
    from app.plugins import catalogue as catalogue_mod
    from app.plugins.registry import parse_ref

    out: dict[str, PinnedChecksums] = {}
    for ref in sorted(set(refs)):
        pid, ver = parse_ref(ref)
        row = await db.scalar(
            select(PluginVersion).where(
                PluginVersion.plugin_id == pid, PluginVersion.version == ver
            )
        )
        if row is None:
            out[ref] = PinnedChecksums(ref, "", None, None, None, False, "not_registered")
            continue
        problem: str | None = None
        if row.artifact_sha256:
            content = await db.scalar(
                select(PluginArtifact.content).where(PluginArtifact.sha256 == row.artifact_sha256)
            )
            if content is None:
                problem = "artifact_missing"
            elif hashlib.sha256(bytes(content)).hexdigest() != row.artifact_sha256:
                problem = "integrity_mismatch"
        elif row.execution_mode == "inproc":
            spec = catalogue_mod.current().get(pid, ver)
            current = closure_checksum(spec) if spec is not None else None
            if current is None:
                problem = "integrity_mismatch"
            elif row.closure_checksum is not None and row.closure_checksum != current:
                problem = "integrity_mismatch"
            elif row.closure_checksum is None:
                problem = "integrity_mismatch"  # not recorded yet: never pinned unverified
        out[ref] = PinnedChecksums(
            ref,
            row.checksum,
            row.closure_checksum,
            row.artifact_sha256,
            row.lockfile_sha256,
            problem is None,
            problem,
        )
    return out


# --- CLI ---------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """`python -m app.plugins.closure --check` (CI / image build) or `--write` (after a
    version bump)."""
    from app.plugins.catalogue import load_builtin_catalogue

    p = argparse.ArgumentParser(prog="python -m app.plugins.closure")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="fail when the lock is out of date")
    g.add_argument("--write", action="store_true", help="rewrite the lock file")
    g.add_argument(
        "--check-distributions",
        action="store_true",
        help="fail when installed third-party versions differ from the lock (image build)",
    )
    args = p.parse_args(argv)
    specs = load_builtin_catalogue()
    if args.write:
        LOCK_PATH.write_text(render_lock(build_lock(specs)))
        print(f"wrote {LOCK_PATH.name}")
        return 0
    lock = load_lock()
    if args.check_distributions:
        bad = []
        for spec in specs:
            c = closure_for_spec(spec)
            entry = lock.get(spec.ref)
            if c is not None and entry is not None and c.checksum != entry["closure_checksum"]:
                bad.append(spec.ref)
        for ref in bad:
            print(f"closure differs from the lock (code or dependency versions): {ref}")
        return 1 if bad else 0
    res = check_lock(specs, lock)
    for ref in res.changed:
        print(f"closure changed without a new version: {ref}")
    for ref in res.missing:
        print(f"not in the lock: {ref}")
    for ref in res.stale:
        print(f"stale lock entry: {ref}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "LOCK_PATH",
    "Closure",
    "ClosureError",
    "LockCheck",
    "PinnedChecksums",
    "build_lock",
    "check_lock",
    "closure_checksum",
    "closure_for_spec",
    "code_matches_lock",
    "compute_closure",
    "load_lock",
    "lock_closure_checksum",
    "locked_entry",
    "pinned_checksums",
]
