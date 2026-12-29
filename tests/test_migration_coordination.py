"""Migration coordination (docs/ops/migration-coordination.md): the CI check, the reservation
registry and the production-change check. Temporary git repositories only; no network."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
sys.path.insert(0, str(ROOT / "scripts" / "dev"))

import check_migrations as cm  # noqa: E402
import migration_registry as reg  # noqa: E402
import prod_status  # noqa: E402

GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *GIT_ID, *args], check=True, capture_output=True, text=True
    ).stdout


def mig_source(rev: str, down: str | None, body: str = "pass") -> str:
    return f'revision = "{rev}"\ndown_revision = {down!r}\n\n\ndef upgrade() -> None:\n    {body}\n'


def add_mig(root: Path, rev: str, down: str | None, slug: str = "m", body: str = "pass") -> str:
    d = root / cm.VERSIONS
    d.mkdir(parents=True, exist_ok=True)
    name = f"20261226_{rev}_{slug}.py"
    (d / name).write_text(mig_source(rev, down, body), encoding="utf-8")
    return name


def chain_of(root: Path) -> list[cm.Migration]:
    return cm.tree_migrations(root)


# -- the tree: one chain, one head --------------------------------------------------------


def test_a_linear_chain_passes(tmp_path: Path) -> None:
    add_mig(tmp_path, "0001", None)
    add_mig(tmp_path, "0002", "0001")
    add_mig(tmp_path, "0003", "0002")
    assert [m.revision for m in chain_of(tmp_path)] == ["0001", "0002", "0003"]


def test_two_migrations_after_one_parent_are_two_heads(tmp_path: Path) -> None:
    add_mig(tmp_path, "0001", None)
    add_mig(tmp_path, "0002", "0001", "a")
    add_mig(tmp_path, "0003", "0001", "b")
    with pytest.raises(cm.CheckError, match="a fork, two heads"):
        chain_of(tmp_path)


def test_the_same_number_twice_is_refused(tmp_path: Path) -> None:
    add_mig(tmp_path, "0001", None)
    add_mig(tmp_path, "0002", "0001", "profile")
    add_mig(tmp_path, "0002", "0001", "builder")
    with pytest.raises(cm.CheckError, match="declared twice"):
        chain_of(tmp_path)


def test_file_name_and_revision_must_agree(tmp_path: Path) -> None:
    add_mig(tmp_path, "0001", None)
    d = tmp_path / cm.VERSIONS
    (d / "20261226_0003_x.py").write_text(mig_source("0002", "0001"), encoding="utf-8")
    with pytest.raises(cm.CheckError, match="the file name says 0003"):
        chain_of(tmp_path)


def test_badly_named_and_merge_migrations_are_refused(tmp_path: Path) -> None:
    add_mig(tmp_path, "0001", None)
    d = tmp_path / cm.VERSIONS
    (d / "0002_no_date.py").write_text(mig_source("0002", "0001"), encoding="utf-8")
    with pytest.raises(cm.CheckError, match="name must be"):
        chain_of(tmp_path)
    (d / "0002_no_date.py").unlink()
    (d / "20261226_0002_merge.py").write_text(
        'revision = "0002"\ndown_revision = ("0001", "x")\n', encoding="utf-8"
    )
    with pytest.raises(cm.CheckError, match="must be one revision"):
        chain_of(tmp_path)


def test_the_repository_itself_has_one_head() -> None:
    chain = chain_of(ROOT)
    assert chain[0].down is None
    assert cm.main(["--root", str(ROOT), "--quiet"]) == 0


# -- against the latest main ---------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    add_mig(r, "0001", None)
    add_mig(r, "0002", "0001")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r


def test_new_migration_after_mains_head_is_compatible(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feature")
    add_mig(repo, "0003", "0002", "feature")
    new = cm.check_base(repo, "main", chain_of(repo))
    assert [m.revision for m in new] == ["0003"]


def test_branch_behind_main_must_rebase(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feature")
    add_mig(repo, "0003", "0002", "feature")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")
    git(repo, "checkout", "-q", "main")
    add_mig(repo, "0003", "0002", "profile")  # someone else merged their 0003 first
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "profile")
    git(repo, "checkout", "-q", "feature")
    with pytest.raises(
        cm.CheckError, match=r"main already has migration 0003 .*rebase on main and renumber"
    ):
        cm.check_base(repo, "main", chain_of(repo))


def test_migrations_on_main_are_immutable(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feature")
    add_mig(repo, "0002", "0001", body="op.drop_table('x')")
    with pytest.raises(cm.CheckError, match="immutable"):
        cm.check_base(repo, "main", chain_of(repo))


# -- other open pull requests --------------------------------------------------------------


def test_stacked_prs_share_the_identical_migration(repo: Path) -> None:
    name = add_mig(repo, "0003", "0002", "budget")
    sha = cm.blob_sha(repo / cm.VERSIONS / name)
    new = [cm.Migration(name, "0003", "0002")]
    others = {104: [("0003", name, sha)], 105: [("0003", name, sha)]}
    cm.check_open_prs(new, {"0003": sha}, others, me=106)


def test_another_pr_adding_the_same_number_is_a_collision(repo: Path) -> None:
    name = add_mig(repo, "0003", "0002", "budget")
    sha = cm.blob_sha(repo / cm.VERSIONS / name)
    new = [cm.Migration(name, "0003", "0002")]
    with pytest.raises(cm.CheckError, match=r"#101 adds 20261226_0003_profile\.py"):
        cm.check_open_prs(new, {"0003": sha}, {101: [("0003", "20261226_0003_profile.py", "x")]}, 7)
    with pytest.raises(cm.CheckError, match="collision"):  # same name, different content
        cm.check_open_prs(new, {"0003": sha}, {101: [("0003", name, "0" * 40)]}, 7)
    cm.check_open_prs(new, {"0003": sha}, {7: [("0003", "other.py", "x")]}, 7)  # itself


def test_the_github_api_must_be_https() -> None:
    with pytest.raises(cm.CheckError, match="non-https"):
        cm.open_pr_revisions("o/r", api="http://example.invalid")


# -- the reservation registry -------------------------------------------------------------


@pytest.fixture
def remote(tmp_path: Path, repo: Path) -> Path:
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(bare)], check=True)
    return bare


def clone(tmp_path: Path, remote: Path, name: str) -> Path:
    c = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(remote), str(c)], check=True)
    return c


def run_reg(c: Path, *args: str) -> int:
    return reg.main(["--root", str(c), *args])


def test_registry_needs_init_then_reserves_after_mains_head(
    tmp_path: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c = clone(tmp_path, remote, "a")
    assert run_reg(c, "next", "--slug", "x", "--branch", "b") == 1
    assert "run `init` once" in capsys.readouterr().err
    assert run_reg(c, "init") == 0
    assert run_reg(c, "next", "--slug", "budget", "--branch", "p5/c") == 0
    assert run_reg(c, "next", "--slug", "observatory", "--branch", "p5/d") == 0
    out = capsys.readouterr().out.split()
    assert out[-2:] == ["0003", "0004"]
    doc = json.loads(
        subprocess.run(
            ["git", "-C", str(remote), "show", f"{reg.BRANCH}:{reg.FILE}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    assert [(e["revision"], e["slug"]) for e in doc["reservations"]] == [
        ("0003", "budget"),
        ("0004", "observatory"),
    ]
    # main itself is untouched: the registry is its own branch
    assert "reservations.json" not in git(remote, "ls-tree", "--name-only", "main")


def test_concurrent_reservations_never_get_the_same_number(tmp_path: Path, remote: Path) -> None:
    assert run_reg(clone(tmp_path, remote, "init"), "init") == 0
    clones = [clone(tmp_path, remote, f"s{i}") for i in range(6)]
    results: list[str] = []

    def reserve(c: Path) -> None:
        r = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "dev" / "migration_registry.py"),
                "--root",
                str(c),
                "--attempts",
                "20",
                "next",
                "--slug",
                c.name,
                "--branch",
                c.name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        results.append(r.stdout.strip())

    threads = [threading.Thread(target=reserve, args=(c,)) for c in clones]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [f"{n:04d}" for n in range(3, 9)]


def test_release_and_prune(
    tmp_path: Path, repo: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c = clone(tmp_path, remote, "a")
    run_reg(c, "init")
    run_reg(c, "next", "--slug", "a", "--branch", "a")  # 0003
    run_reg(c, "next", "--slug", "b", "--branch", "b")  # 0004
    assert run_reg(c, "release", "0004") == 0
    # 0003 merges to main: prune drops it
    add_mig(c, "0003", "0002", "a")
    git(c, "add", "-A")
    git(c, "commit", "-q", "-m", "a")
    git(c, "push", "-q", "origin", "main")
    assert run_reg(c, "prune") == 0
    capsys.readouterr()
    assert run_reg(c, "list") == 0
    assert capsys.readouterr().out == ""
    assert run_reg(c, "next", "--slug", "c", "--branch", "c") == 0
    assert capsys.readouterr().out.strip() == "0004"


# -- has production moved under this branch? ----------------------------------------------


def test_prod_status_flags_a_stale_branch(
    tmp_path: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c = clone(tmp_path, remote, "dev")
    other = clone(tmp_path, remote, "other")
    status = tmp_path / "status"  # no production-backend.json: falls back to origin/main
    assert prod_status.main(["--root", str(c), "--status-dir", str(status)]) == 0
    git(c, "checkout", "-q", "-b", "feature")
    add_mig(c, "0003", "0002", "feature")
    add_mig(other, "0003", "0002", "profile")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "profile")
    git(other, "push", "-q", "origin", "main")
    capsys.readouterr()
    assert prod_status.main(["--root", str(c), "--status-dir", str(status)]) == 3
    out = capsys.readouterr().out
    assert "PRODUCTION CHANGED" in out
    assert "production has that this branch does not: 0003" in out
    assert "COLLISION" in out


def test_prod_status_reads_what_the_deploy_recorded(
    tmp_path: Path, repo: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c = clone(tmp_path, remote, "dev")
    status = tmp_path / "status"
    status.mkdir()
    sha = git(c, "rev-parse", "HEAD").strip()
    (status / "production-backend.json").write_text(
        json.dumps({"sha": sha, "pr": 9, "migration_head": "0002", "deployed_at": "t"})
    )
    assert prod_status.main(["--root", str(c), "--status-dir", str(status)]) == 0
    out = capsys.readouterr().out
    assert "PR #9, migration head 0002" in out


# -- deploy.sh: the same check before anything changes, and the production record ---------


def _deploy_with(tmp_path: Path, migs: list[tuple[str, str | None, str]]) -> tuple[object, Path]:
    """The real deploy.sh (tests/test_v161_deploy_scripts.py harness) on a commit that carries
    the checker and these migrations."""
    import shutil

    from tests.test_v161_deploy_scripts import READY, Deploy

    if not shutil.which("flock"):
        pytest.skip("flock not installed")
    dep = Deploy(tmp_path)
    seed = tmp_path / "seed"
    (seed / "scripts" / "ci").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "ci" / "check_migrations.py", seed / "scripts" / "ci")
    for rev, down, slug in migs:
        add_mig(seed, rev, down, slug)
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "Merge pull request #77 from x/y")
    git(seed, "push", "-q", "origin", "main")
    dep.new = git(seed, "rev-parse", "HEAD").strip()
    status = tmp_path / "ops-status"
    return dep.run([f"200|{READY}"], OPS_STATUS_DIR=str(status)), status


def test_deploy_refuses_two_heads_before_changing_anything(tmp_path: Path) -> None:
    r, status = _deploy_with(
        tmp_path, [("0001", None, "a"), ("0002", "0001", "profile"), ("0003", "0001", "builder")]
    )
    assert r.returncode == 3, r.stdout + r.stderr  # type: ignore[attr-defined]
    assert "migrations:" in r.stdout + r.stderr  # type: ignore[attr-defined]
    assert not (status / "production-backend.json").exists()


def test_deploy_records_what_production_now_runs(tmp_path: Path) -> None:
    r, status = _deploy_with(tmp_path, [("0001", None, "a"), ("0002", "0001", "b")])
    assert r.returncode == 0, r.stdout + r.stderr  # type: ignore[attr-defined]
    doc = json.loads((status / "production-backend.json").read_text())
    assert doc["migration_head"] == "0002" and doc["pr"] == 77 and len(doc["sha"]) == 40
    assert (status / "production-backend.json").stat().st_mode & 0o777 == 0o644
    assert "pr=77 migration_head=0002" in (status / "production-changes.log").read_text()
