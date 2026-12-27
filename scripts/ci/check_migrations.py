#!/usr/bin/env python3
"""Migration coordination checks (docs/ops/migration-coordination.md). Standard library only:
it runs in CI, in scripts/deploy.sh on the host (before anything changes) and locally.

    python3 scripts/ci/check_migrations.py                      # the tree: one valid chain
    python3 scripts/ci/check_migrations.py --base origin/main   # + compatible with latest main
    python3 scripts/ci/check_migrations.py --base origin/main \
        --open-prs SVSKHD/Aureon_agents_Assembler --pr 123      # + no collision with open PRs

Checks, all fatal (exit 1):

* tree: every file in alembic/versions is `YYYYMMDD_NNNN_slug.py` and declares `revision` equal
  to its NNNN; revisions are unique; `down_revision` is one revision (no merges); the chain has
  exactly one root and exactly one head, and every file is on it.
* --base REF: no migration that exists on REF was changed or removed (applied migrations are
  immutable); REF's head is on this tree's chain (else main moved: rebase); every new migration
  is numbered after REF's head.
* --open-prs REPO: no other open pull request adds a migration with the same revision as one
  this tree adds (GitHub API; GITHUB_TOKEN is used when set, never printed).

Revisions are read statically (ast), never imported or executed.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

VERSIONS = "alembic/versions"
NAME_RE = re.compile(r"^(\d{8})_(\d{4})_[a-z0-9_]+\.py$")


@dataclass(frozen=True)
class Migration:
    file: str
    revision: str
    down: str | None


class CheckError(Exception):
    pass


def _literal(tree: ast.Module, name: str) -> object:
    for node in tree.body:
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id == name:
            return ast.literal_eval(value)
    raise CheckError(f"no `{name} = ...` assignment")


def parse(file: str, source: str) -> Migration:
    try:
        tree = ast.parse(source, filename=file)
        rev, down = _literal(tree, "revision"), _literal(tree, "down_revision")
    except (SyntaxError, ValueError, CheckError) as exc:
        raise CheckError(f"{file}: cannot read revision/down_revision ({exc})") from None
    if not isinstance(rev, str):
        raise CheckError(f"{file}: revision must be a string")
    if down is not None and not isinstance(down, str):
        raise CheckError(f"{file}: down_revision must be one revision (merge migrations: no)")
    return Migration(file, rev, down)


def check_chain(migs: list[Migration], files: list[str]) -> list[Migration]:
    """The migrations in order, root first. Raises CheckError on any problem."""
    errors: list[str] = []
    for f in files:
        if f == "__init__.py" or not f.endswith(".py"):
            continue
        if not NAME_RE.match(f):
            errors.append(f"{f}: name must be YYYYMMDD_NNNN_slug.py")
    by_rev: dict[str, Migration] = {}
    for m in migs:
        num = NAME_RE.match(m.file)
        if num and num.group(2) != m.revision:
            errors.append(
                f"{m.file}: revision is {m.revision!r}, the file name says {num.group(2)}"
            )
        if m.revision in by_rev:
            errors.append(
                f"revision {m.revision} is declared twice: {by_rev[m.revision].file}, {m.file}"
            )
        by_rev[m.revision] = m
    if errors:
        raise CheckError("\n".join(errors))
    roots = [m for m in migs if m.down is None]
    children: dict[str, list[Migration]] = {}
    for m in migs:
        if m.down is not None:
            if m.down not in by_rev:
                errors.append(f"{m.file}: down_revision {m.down} does not exist")
            children.setdefault(m.down, []).append(m)
    heads = [m for m in migs if m.revision not in children]
    for parent, kids in children.items():
        if len(kids) > 1:
            names = ", ".join(sorted(k.file for k in kids))
            errors.append(f"{len(kids)} migrations follow {parent} (a fork, two heads): {names}")
    if len(roots) != 1:
        errors.append(f"expected one root migration, found {len(roots)}")
    if len(heads) != 1:
        errors.append(
            f"expected one head, found {len(heads)}: " + ", ".join(m.revision for m in heads)
        )
    if errors:
        raise CheckError("\n".join(errors))
    chain = [roots[0]]
    while chain[-1].revision in children:
        chain.append(children[chain[-1].revision][0])
    if len(chain) != len(migs):
        raise CheckError("some migrations are not on the chain from the root")
    return chain


def tree_migrations(root: Path) -> list[Migration]:
    d = root / VERSIONS
    files = sorted(p.name for p in d.iterdir() if p.is_file())
    migs = [parse(f, (d / f).read_text(encoding="utf-8")) for f in files if NAME_RE.match(f)]
    return check_chain(migs, files)


def _git(root: Path, *args: str) -> str:
    argv = ["git", "-C", str(root), *args]
    # fixed git argv, no shell; git from PATH as everywhere else in CI and deploy.sh
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout  # noqa: S603


def ref_migrations(root: Path, ref: str) -> dict[str, tuple[str, str]]:
    """revision -> (file, source) on a git ref."""
    out: dict[str, tuple[str, str]] = {}
    for f in _git(root, "ls-tree", "--name-only", f"{ref}:{VERSIONS}").split():
        if NAME_RE.match(f):
            src = _git(root, "show", f"{ref}:{VERSIONS}/{f}")
            out[parse(f, src).revision] = (f, src)
    return out


def check_base(root: Path, ref: str, chain: list[Migration]) -> list[Migration]:
    """New migrations (not on ref), after checking compatibility with ref."""
    base = ref_migrations(root, ref)
    if not base:
        raise CheckError(f"{ref} has no migrations (wrong ref?)")
    base_chain = check_chain(
        [parse(f, s) for f, s in base.values()], sorted(f for f, _ in base.values())
    )
    base_head = base_chain[-1]
    d = root / VERSIONS
    errors = []
    mine = {m.revision: m for m in chain}
    for rev, (f, src) in base.items():
        if rev not in mine:
            errors.append(f"migration {rev} ({f}) exists on {ref} but not here: rebase on {ref}")
        elif mine[rev].file != f:
            errors.append(
                f"{ref} already has migration {rev} ({f}); this branch uses {rev} for "
                f"{mine[rev].file}: rebase on {ref} and renumber after its head"
            )
        elif (d / f).read_text(encoding="utf-8") != src:
            errors.append(
                f"migration {rev} ({f}) differs from {ref}: applied migrations are immutable"
            )
    if errors:
        raise CheckError("\n".join(errors))
    new = [m for m in chain if m.revision not in base]
    if new and new[0].down != base_head.revision:
        raise CheckError(
            f"the first new migration {new[0].file} follows {new[0].down}, but {ref}'s head is "
            f"{base_head.revision}: rebase on {ref} and renumber"
        )
    for m in new:
        if (
            m.revision.isdigit()
            and base_head.revision.isdigit()
            and int(m.revision) <= int(base_head.revision)
        ):
            raise CheckError(
                f"{m.file}: {m.revision} is not after {ref}'s head {base_head.revision}"
            )
    return new


def _api(url: str) -> object:
    if not url.startswith("https://"):
        raise CheckError(f"refusing a non-https API URL: {url}")
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})  # noqa: S310
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (fixed https host)
        return json.load(r)


Added = tuple[str, str, str]  # (revision, file name, git blob sha)


def open_pr_revisions(repo: str, api: str = "https://api.github.com") -> dict[int, list[Added]]:
    """PR number -> the migrations that PR's diff adds under alembic/versions."""
    out: dict[int, list[Added]] = {}
    page = 1
    while True:
        prs = _api(f"{api}/repos/{repo}/pulls?state=open&per_page=100&page={page}")
        assert isinstance(prs, list)
        for pr in prs:
            added: list[Added] = []
            fpage = 1
            while True:
                files = _api(
                    f"{api}/repos/{repo}/pulls/{pr['number']}/files?per_page=100&page={fpage}"
                )
                assert isinstance(files, list)
                for f in files:
                    path = f["filename"]
                    if path.startswith(VERSIONS + "/") and f.get("status") in ("added", "renamed"):
                        name = path.rsplit("/", 1)[1]
                        m = NAME_RE.match(name)
                        if m:
                            added.append((m.group(2), name, str(f.get("sha") or "")))
                if len(files) < 100:
                    break
                fpage += 1
            if added:
                out[int(pr["number"])] = sorted(added)
        if len(prs) < 100:
            return out
        page += 1


def blob_sha(path: Path) -> str:
    return _git(path.parent, "hash-object", str(path)).strip()


def check_open_prs(
    new: list[Migration], ours: dict[str, str], others: dict[int, list[Added]], me: int | None
) -> None:
    """A collision is another open PR adding the same revision as a *different* migration (other
    file name or content). The identical file in another PR is the same migration: a stacked
    PR below this one, or this branch under another PR."""
    mine = {m.revision: m.file for m in new}
    clashes = [
        f"#{n} adds {name} as migration {rev}; this branch has {mine[rev]}"
        for n, added in sorted(others.items())
        if n != me
        for rev, name, sha in added
        if rev in mine and (name != mine[rev] or (sha and sha != ours.get(rev)))
    ]
    if clashes:
        raise CheckError(
            "migration revision collision with another open pull request:\n  "
            + "\n  ".join(clashes)
            + "\nReserve a free number (scripts/dev/migration_registry.py next) and renumber."
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    ap.add_argument("--base", help="git ref the tree must be compatible with (e.g. origin/main)")
    ap.add_argument("--open-prs", metavar="OWNER/REPO", help="check collisions with open PRs")
    ap.add_argument("--pr", type=int, help="this tree's PR number (excluded from --open-prs)")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--print-head", action="store_true", help="print only the head revision")
    a = ap.parse_args(argv)
    try:
        chain = tree_migrations(a.root)
        if a.print_head:
            print(chain[-1].revision)
            return 0
        msg = f"migrations OK: {len(chain)} on one chain, head {chain[-1].revision}"
        new: list[Migration] = []
        if a.base:
            new = check_base(a.root, a.base, chain)
            msg += (
                f"; compatible with {a.base}; new: {', '.join(m.revision for m in new) or 'none'}"
            )
        if a.open_prs and new:
            try:
                others = open_pr_revisions(a.open_prs)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                raise CheckError(f"cannot read open pull requests: {exc}") from None
            ours = {m.revision: blob_sha(a.root / VERSIONS / m.file) for m in new}
            check_open_prs(new, ours, others, a.pr)
            msg += f"; no collision with {len(others)} open PR(s) that add migrations"
    except CheckError as exc:
        print(f"MIGRATION CHECK FAILED\n{exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"MIGRATION CHECK FAILED\ngit: {exc.stderr.strip()}", file=sys.stderr)
        return 1
    if not a.quiet:
        print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
