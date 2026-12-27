#!/usr/bin/env python3
"""Has production changed under this branch? (docs/ops/migration-coordination.md)

    python3 scripts/dev/prod_status.py            # exit 0 up to date, 3 production moved

Reads what production runs from OPS_STATUS_DIR/production-backend.json (written by
scripts/deploy.sh after every healthy deploy; on the server) and falls back to origin/main
elsewhere. Production has moved under this branch when that commit is not in HEAD's history:
the script then lists the commits and the migrations they added, and the branch must be rebased
(and its own migrations renumbered) before it can merge. Standard library and git only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
import check_migrations as cm

STATUS_DIR = "/mnt/spasta-data/ops-status"


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed git argv, no shell
        ["git", "-C", str(root), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=check,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--branch", default="main")
    ap.add_argument(
        "--status-dir", type=Path, default=Path(os.environ.get("OPS_STATUS_DIR", STATUS_DIR))
    )
    a = ap.parse_args(argv)
    git(a.root, "fetch", "--quiet", a.remote, a.branch)
    source, status = f"{a.remote}/{a.branch}", None
    sha = git(a.root, "rev-parse", "FETCH_HEAD").stdout.strip()
    f = a.status_dir / "production-backend.json"
    if f.is_file():
        try:
            status = json.loads(f.read_text())
            sha, source = status["sha"], str(f)
        except (OSError, ValueError, KeyError):
            status = None
    known = git(a.root, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0
    if not known:
        print(f"production runs {sha[:12]} ({source}), which this clone does not have: fetch first")
        return 3
    d = a.root / cm.VERSIONS
    mine = {
        cm.parse(f.name, f.read_text(encoding="utf-8")).revision: f.name
        for f in sorted(d.iterdir())
        if cm.NAME_RE.match(f.name)
    }
    head = max(mine, default="none")
    line = f"production: {sha[:12]} ({source})"
    if status:
        line += f", PR #{status.get('pr')}, migration head {status.get('migration_head')}"
        line += f", deployed {status.get('deployed_at')}"
    print(line)
    if git(a.root, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode == 0:
        print(f"this branch contains production; its migration head is {head}")
        return 0
    log = git(a.root, "log", "--oneline", "--no-decorate", f"HEAD..{sha}").stdout.strip()
    print("PRODUCTION CHANGED under this branch. Not in your history:")
    print("  " + "\n  ".join(log.splitlines()[:30]))
    prod = cm.ref_migrations(a.root, sha)
    names = set(mine.values())
    added = sorted(r for r, (f, _) in prod.items() if f not in names)
    if added:
        print("Migrations production has that this branch does not: " + ", ".join(added))
    clash = sorted(r for r, f in mine.items() if r in prod and prod[r][0] != f)
    if clash:
        print("COLLISION: your migrations reuse production numbers: " + ", ".join(clash))
    print(f"Rebase on {a.remote}/{a.branch}; renumber new migrations after its head.")
    return 3


if __name__ == "__main__":
    sys.exit(main())
