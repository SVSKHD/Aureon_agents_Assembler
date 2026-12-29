#!/usr/bin/env python3
"""Shared migration number reservations (docs/ops/migration-coordination.md).

The registry is `reservations.json` on the `migration-registry` branch of origin. That branch is
never deployed (the deploy poller follows main only) and is written with git plumbing, so no
checkout is touched. A reservation is atomic: the push of the new registry commit is rejected
when another session pushed first, and the number is then recomputed and retried.

    python3 scripts/dev/migration_registry.py next --slug builder_ai_reservations
    python3 scripts/dev/migration_registry.py list
    python3 scripts/dev/migration_registry.py release 0056
    python3 scripts/dev/migration_registry.py prune        # drop numbers now on main
    python3 scripts/dev/migration_registry.py init         # once: create the branch

`next` takes the first number after the highest of: main's head, every reservation, and (with
--repo) every migration an open pull request adds. Standard library and git only.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
import check_migrations as cm

BRANCH = "migration-registry"
FILE = "reservations.json"


class RegistryError(Exception):
    pass


def git(root: Path, *args: str, stdin: str | None = None, check: bool = True) -> str:
    r = subprocess.run(  # noqa: S603 - fixed git argv, no shell
        ["git", "-C", str(root), *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
    )
    if check and r.returncode != 0:
        raise RegistryError(f"git {' '.join(args[:2])}: {r.stderr.strip()}")
    return r.stdout


def fetch(root: Path, remote: str) -> str | None:
    """The registry commit on the remote (fetched locally); None when there is none yet."""
    out = git(root, "ls-remote", remote, f"refs/heads/{BRANCH}").split()
    if not out:
        return None
    git(root, "fetch", "--quiet", remote, f"refs/heads/{BRANCH}")
    return out[0]


def read(root: Path, commit: str) -> list[dict[str, str]]:
    doc = json.loads(git(root, "show", f"{commit}:{FILE}"))
    entries = doc.get("reservations", [])
    if not isinstance(entries, list):
        raise RegistryError("reservations.json: `reservations` must be a list")
    return entries


def write(
    root: Path, remote: str, parent: str | None, entries: list[dict[str, str]], msg: str
) -> bool:
    """Push a new registry commit; False when the remote moved (someone else pushed first)."""
    body = json.dumps({"format": 1, "reservations": entries}, indent=2, sort_keys=True) + "\n"
    blob = git(root, "hash-object", "-w", "--stdin", stdin=body).strip()
    tree = git(root, "mktree", stdin=f"100644 blob {blob}\t{FILE}\n").strip()
    env_args = ["-c", "user.name=migration-registry", "-c", "user.email=noreply@localhost"]
    argv = [*env_args, "commit-tree", tree, "-m", msg]
    if parent:
        argv[len(env_args) + 2 : len(env_args) + 2] = ["-p", parent]
    commit = git(root, *argv).strip()
    r = subprocess.run(  # noqa: S603
        ["git", "-C", str(root), "push", "--quiet", remote, f"{commit}:refs/heads/{BRANCH}"],  # noqa: S607
        capture_output=True,
        text=True,
    )
    if r.returncode == 0:
        return True
    if "rejected" in r.stderr or "non-fast-forward" in r.stderr or "fetch first" in r.stderr:
        return False
    raise RegistryError(f"git push: {r.stderr.strip()}")


def main_revisions(root: Path, remote: str, branch: str) -> list[str]:
    git(root, "fetch", "--quiet", remote, branch)
    return sorted(cm.ref_migrations(root, "FETCH_HEAD"))


def next_number(used: list[str]) -> str:
    nums = [int(u) for u in used if u.isdigit()]
    return f"{(max(nums) if nums else 0) + 1:04d}"


def who() -> str:
    return (
        os.environ.get("MIGRATION_REGISTRY_OWNER") or f"{getpass.getuser()}@{socket.gethostname()}"
    )


def cmd_next(a: argparse.Namespace) -> int:
    branch = a.branch or git(a.root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    for _ in range(a.attempts):
        on_main = main_revisions(a.root, a.remote, a.main)
        parent = fetch(a.root, a.remote)
        if parent is None:
            raise RegistryError(f"no {BRANCH} branch on {a.remote}: run `init` once")
        entries = read(a.root, parent)
        used = on_main + [e["revision"] for e in entries]
        if a.repo:
            for added in cm.open_pr_revisions(a.repo).values():
                used += [rev for rev, _name, _sha in added]
        rev = next_number(used)
        entry = {
            "revision": rev,
            "slug": a.slug,
            "branch": branch,
            "owner": who(),
            "reserved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        if write(a.root, a.remote, parent, [*entries, entry], f"reserve {rev} {a.slug} ({branch})"):
            print(rev)
            return 0
    raise RegistryError(f"could not reserve after {a.attempts} attempts (busy registry)")


def _rewrite(a: argparse.Namespace, keep: object, what: str) -> int:
    for _ in range(a.attempts):
        parent = fetch(a.root, a.remote)
        if parent is None:
            raise RegistryError(f"no {BRANCH} branch on {a.remote}")
        entries = read(a.root, parent)
        kept = [e for e in entries if keep(e)]  # type: ignore[operator]
        if kept == entries:
            print(f"{what}: nothing to change")
            return 0
        dropped = ", ".join(e["revision"] for e in entries if e not in kept)
        if write(a.root, a.remote, parent, kept, f"{what} {dropped}"):
            print(f"{what}: {dropped}")
            return 0
    raise RegistryError("busy registry")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--main", default="main")
    ap.add_argument("--attempts", type=int, default=8)
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("next")
    n.add_argument("--slug", required=True)
    n.add_argument("--branch")
    n.add_argument("--repo", help="OWNER/REPO: also skip numbers open PRs add")
    sub.add_parser("list")
    r = sub.add_parser("release")
    r.add_argument("revision")
    sub.add_parser("prune")
    sub.add_parser("init")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "next":
            return cmd_next(a)
        if a.cmd == "list":
            parent = fetch(a.root, a.remote)
            for e in read(a.root, parent) if parent else []:
                print(
                    f"{e['revision']}  {e['slug']:<32} {e['branch']:<32} "
                    f"{e['owner']}  {e['reserved_at']}"
                )
            return 0
        if a.cmd == "release":
            return _rewrite(a, lambda e: e["revision"] != a.revision, "release")
        if a.cmd == "prune":
            on_main = set(main_revisions(a.root, a.remote, a.main))
            return _rewrite(a, lambda e: e["revision"] not in on_main, "prune")
        if a.cmd == "init":
            if fetch(a.root, a.remote):
                print(f"{BRANCH} already exists")
                return 0
            write(a.root, a.remote, None, [], "init migration registry")
            print(f"created {BRANCH} on {a.remote}")
            return 0
    except (RegistryError, cm.CheckError) as exc:
        print(f"migration registry: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
