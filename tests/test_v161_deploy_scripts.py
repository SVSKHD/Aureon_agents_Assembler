"""V1.6.1 A3/A4: scripts/deploy.sh never promotes an unhealthy release.

The real deploy.sh runs in a throwaway clone (origin = a local bare repo) with a fake `docker`
and a fake `curl` on PATH. A release is promoted (last-good marker written) only when the
schema check passes AND /api/health/ready answers HTTP 200 with {"status": "ready"} and every
check ok, twice in a row. Anything else rolls back to the previous commit and image and leaves
the marker on the previous good deploy. Exit 1 = rolled back healthy, 2 = rollback unhealthy.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
READY = json.dumps({"status": "ready", "checks": {"postgres": {"ok": True}, "redis": {"ok": True}}})
NOT_READY = json.dumps(
    {"status": "not_ready", "checks": {"postgres": {"ok": False}, "redis": {"ok": True}}}
)
LYING = json.dumps(  # 200 + "ready", but a check failed: still not promotable
    {"status": "ready", "checks": {"postgres": {"ok": False}, "redis": {"ok": True}}}
)

DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$FAKE/docker.log"
case "$*" in
  "image inspect"*) exit 0 ;;
  "compose config --quiet") exit "${CONFIG_RC:-0}" ;;
  "compose ps --quiet api") echo "cid-api"; exit 0 ;;
  "compose config --images") printf '%s\n' ${PREBUILT_IMAGES:-} busybox:1.36.1; exit 0 ;;
  "inspect --format"*:rel-*) echo "${PREBUILT_REV-$AUREON_GIT_SHA}"; exit 0 ;;
  "inspect --format"*) echo "${FAKE_REVISION-$AUREON_GIT_SHA}"; exit 0 ;;
  *"app.workers.deploy_progress"*)
    cat >>"$FAKE/progress.jsonl"
    echo >>"$FAKE/progress.jsonl"
    exit 0 ;;
  "tag aureon-agentic:rollback aureon-agentic:dev") touch "$FAKE/rolled"; exit 0 ;;
  *"app.workers.migrate --check"*)
    # The recorded revision: APPLIED_BEFORE until the upgrade ran, then APPLIED_AFTER.
    applied="${APPLIED_BEFORE-[\"0054\"]}"
    [[ -e "$FAKE/migrated" ]] && applied="${APPLIED_AFTER-$applied}"
    [[ -e "$FAKE/migrated" || -z "${UNREADABLE_BEFORE:-}" ]] || exit 1
    echo '=== aureon migration check ==='
    echo "{\"state\": \"${CHECK_STATE:-at_head}\", \"applied\": $applied}"
    [[ -e "$FAKE/migrated" ]] || exit "${PRE_CHECK_RC:-${CHECK_RC:-0}}"
    exit "${CHECK_RC:-0}" ;;
  *"app.workers.migrate --downgrade-to"*)
    echo '=== aureon rollback plan ==='
    echo "${PLAN_JSON:-{\"automatic\": true, \"reason\": null\}}"
    rc="${DOWNGRADE_RC:-0}"
    ((rc == 0)) && [[ -z "${DOWNGRADE_STUCK:-}" ]] && rm -f "$FAKE/migrated"
    exit "$rc" ;;
  "compose build --quiet") exit "${BUILD_RC:-0}" ;;
  *"run --rm migrate"*)
    rc="${MIGRATE_RC:-0}"
    ((rc == 0)) || [[ -n "${PARTIAL_MIGRATE:-}" ]] && touch "$FAKE/migrated"
    exit "$rc" ;;
  *"app.workers.deploy_record start"*) echo 17; exit 0 ;;
  *) exit 0 ;;
esac
"""

# Answers from $FAKE/new.seq before the rollback and $FAKE/old.seq after it. One "code|body"
# per line; each call consumes a line, the last line repeats.
CURL = r"""#!/usr/bin/env bash
out=/dev/stdout
while (($#)); do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -w|--max-time) shift 2 ;;
    *) shift ;;
  esac
done
seq="$FAKE/new.seq"; [[ -e "$FAKE/rolled" ]] && seq="$FAKE/old.seq"
line="$(head -n 1 "$seq")"
if (( $(wc -l <"$seq") > 1 )); then tail -n +2 "$seq" >"$seq.t" && mv "$seq.t" "$seq"; fi
echo "${line%%|*}" >>"$FAKE/curl.log"
printf '%s' "${line#*|}" >"$out"
printf '%s' "${line%%|*}"
"""


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class Deploy:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.fake = tmp / "fake"
        self.bin = tmp / "bin"
        self.logs = tmp / "logs"
        for d in (self.fake, self.bin, self.logs):
            d.mkdir()
        for name, body in (("docker", DOCKER), ("curl", CURL)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        origin = tmp / "origin.git"
        _git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        seed = tmp / "seed"
        _git(tmp, "clone", "-q", str(origin), str(seed))
        _git(seed, "checkout", "-q", "-b", "main")
        (seed / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "deploy.sh", seed / "scripts" / "deploy.sh")
        (seed / "VERSION").write_text("old\n")
        _git(seed, "add", ".")
        _git(seed, "commit", "-q", "-m", "old")
        _git(seed, "push", "-q", "origin", "main")
        self.old = _git(seed, "rev-parse", "HEAD")
        self.repo = tmp / "server"
        _git(tmp, "clone", "-q", str(origin), str(self.repo))
        (seed / "VERSION").write_text("new\n")
        _git(seed, "commit", "-q", "-am", "new")
        _git(seed, "push", "-q", "origin", "main")
        self.new = _git(seed, "rev-parse", "HEAD")
        self.marker = self.logs / ".deployed-backend"
        self.marker.write_text(self.old + "\n")

    def run(self, new: list[str], old: list[str] | None = None, **env: str) -> Any:
        (self.fake / "new.seq").write_text("\n".join(new) + "\n")
        (self.fake / "old.seq").write_text("\n".join(old or [f"200|{READY}"]) + "\n")
        return subprocess.run(
            ["bash", str(self.repo / "scripts" / "deploy.sh")],
            env={
                **os.environ,
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "FAKE": str(self.fake),
                "DEPLOY_LOG_DIR": str(self.logs),
                "DEPLOY_READY_SECONDS": "3",
                "DEPLOY_ROLLBACK_READY_SECONDS": "3",
                "DEPLOY_READY_INTERVAL": "0.05",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    def docker(self) -> list[str]:
        log = self.fake / "docker.log"
        return log.read_text().splitlines() if log.exists() else []

    def head(self) -> str:
        return _git(self.repo, "rev-parse", "HEAD")

    def promoted(self) -> str:
        return self.marker.read_text().strip()


@pytest.fixture
def dep(tmp_path: Path) -> Deploy:
    if not shutil.which("flock"):
        pytest.skip("flock not installed")
    return Deploy(tmp_path)


def test_healthy_release_is_promoted(dep: Deploy) -> None:
    r = dep.run([f"200|{READY}"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert dep.promoted() == dep.new and dep.head() == dep.new
    calls = dep.docker()
    check = next(i for i, c in enumerate(calls) if "--check" in c)
    up = next(i for i, c in enumerate(calls) if c == "compose up -d")
    assert check < up, calls  # the schema is verified before the new release starts
    assert not (dep.fake / "rolled").exists()


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (f"503|{NOT_READY}", "HTTP 503"),
        ("200|<html>nginx default page</html>", "not JSON"),
        (f"200|{NOT_READY}", "status='not_ready'"),
        (f"200|{LYING}", "failing: postgres"),
        ('200|{"status": "ready"}', "no checks"),
        ("000|", "HTTP 000"),
    ],
)
def test_unready_release_is_never_promoted(dep: Deploy, answer: str, why: str) -> None:
    r = dep.run([answer])
    assert r.returncode == 1, r.stdout + r.stderr
    assert why in r.stdout, r.stdout
    assert "ROLLED BACK" in r.stdout
    assert dep.promoted() == dep.old  # the previous good deploy stays recorded
    assert dep.head() == dep.old
    assert (dep.fake / "rolled").exists()  # :rollback image re-tagged :dev


def test_flapping_readiness_is_not_promoted(dep: Deploy) -> None:
    flap = [f"200|{READY}", f"503|{NOT_READY}"] * 40
    r = dep.run(flap)
    assert r.returncode == 1, r.stdout
    assert dep.promoted() == dep.old


def test_needs_consecutive_passes_then_promotes(dep: Deploy) -> None:
    r = dep.run([f"503|{NOT_READY}", f"200|{READY}", f"200|{READY}"])
    assert r.returncode == 0, r.stdout
    assert dep.promoted() == dep.new
    codes = (dep.fake / "curl.log").read_text().split()
    assert codes[:3] == ["503", "200", "200"]


@pytest.mark.parametrize(("rc", "state", "msg"), [("3", "pending", "PENDING"),
                                                 ("4", "diverged", "DIVERGED")])  # fmt: skip
def test_schema_not_at_head_blocks_the_release(dep: Deploy, rc: str, state: str, msg: str) -> None:
    r = dep.run([f"200|{READY}"], CHECK_RC=rc, CHECK_STATE=state)
    assert r.returncode == 1, r.stdout
    assert f"migrations: {msg}" in r.stdout
    calls = dep.docker()
    # The new release never started: the only `up -d` is the rollback's.
    rolled = calls.index("tag aureon-agentic:rollback aureon-agentic:dev")
    ups = [i for i, c in enumerate(calls) if c == "compose up -d"]
    assert ups and all(i > rolled for i in ups), calls
    assert dep.promoted() == dep.old


def test_failed_migration_rolls_back(dep: Deploy) -> None:
    """migrate failed and recorded nothing new (Postgres rolls a failed upgrade back): the
    database never left its revision, so rolling the images back is safe."""
    r = dep.run([f"200|{READY}"], MIGRATE_RC="1")
    assert r.returncode == 1, r.stdout
    assert "migrations: at head" not in r.stdout  # the post-migrate check never ran
    assert "database: still at 0054" in r.stdout
    assert dep.promoted() == dep.old
    assert not any("--downgrade-to" in c for c in dep.docker())


# --- Phase 5 (B-13): database-aware rollback ------------------------------------------------

CROSSED = {"APPLIED_BEFORE": '["0054"]', "APPLIED_AFTER": '["0055"]'}
BLOCKED_REASON = "not marked keep_data (irreversible or uncertain): 0055"
BLOCKED_PLAN = json.dumps({"automatic": False, "reason": BLOCKED_REASON})


def phases(dep: Deploy) -> str:
    return (dep.logs / ".deploy-backend.phases").read_text()


def test_revision_is_recorded_before_migrate(dep: Deploy) -> None:
    # Before migrate the new image reports "pending" (exit 3): normal, the JSON still counts.
    r = dep.run([f"200|{READY}"], PRE_CHECK_RC="3", **CROSSED)
    assert r.returncode == 0, r.stdout
    calls = dep.docker()
    pre = next(i for i, c in enumerate(calls) if "--check" in c)
    migrate = calls.index("compose run --rm migrate")
    assert pre < migrate, calls
    assert "db_revision_before=0054" in phases(dep)


def test_unhealthy_release_after_an_uncertain_migration_is_left_for_the_owner(
    dep: Deploy,
) -> None:
    r = dep.run([f"503|{NOT_READY}"], DOWNGRADE_RC="5", PLAN_JSON=BLOCKED_PLAN, **CROSSED)
    assert r.returncode == 4, r.stdout
    assert "ROLLBACK BLOCKED" in r.stdout and "0055" in r.stdout
    assert not (dep.fake / "rolled").exists()  # images NOT re-tagged
    assert dep.head() == dep.new  # checkout NOT reset
    assert dep.promoted() == dep.old  # never promoted
    p = phases(dep)
    assert "rollback_blocked=" in p and "stage=rolling_back|failed|" in p
    assert "db_downgraded" not in p
    # the only compose up is the failed release's own; nothing was restarted afterwards
    assert dep.docker().count("compose up -d") == 1


def test_keep_data_migrations_are_downgraded_before_the_images(dep: Deploy) -> None:
    r = dep.run([f"503|{NOT_READY}"], PRE_CHECK_RC="3", **CROSSED)
    assert r.returncode == 1, r.stdout
    assert "downgraded to 0054" in r.stdout and "ROLLED BACK" in r.stdout
    calls = dep.docker()
    down = next(i for i, c in enumerate(calls) if "--downgrade-to 0054" in c)
    tag = calls.index("tag aureon-agentic:rollback aureon-agentic:dev")
    assert down < tag, calls  # database first, with the new image still tagged :dev
    assert "db_downgraded=0054" in phases(dep)
    assert dep.head() == dep.old and dep.promoted() == dep.old


def test_a_downgrade_that_does_not_reach_the_target_blocks(dep: Deploy) -> None:
    r = dep.run([f"503|{NOT_READY}"], DOWNGRADE_STUCK="1", **CROSSED)
    assert r.returncode == 4, r.stdout
    assert "not 0054" in r.stdout
    assert not (dep.fake / "rolled").exists()


def test_a_failing_downgrade_blocks(dep: Deploy) -> None:
    r = dep.run([f"503|{NOT_READY}"], DOWNGRADE_RC="1", **CROSSED)
    assert r.returncode == 4, r.stdout
    assert "downgrade from 0055 to 0054 failed" in r.stdout


def test_an_unrecorded_revision_blocks_after_migrate(dep: Deploy) -> None:
    r = dep.run([f"503|{NOT_READY}"], UNREADABLE_BEFORE="1", **CROSSED)
    assert r.returncode == 4, r.stdout
    assert "db_revision_before=unknown" in phases(dep)
    assert "was not recorded" in r.stdout
    assert not any("--downgrade-to" in c for c in dep.docker())


def test_partly_applied_migrations_are_not_rolled_back_blindly(dep: Deploy) -> None:
    r = dep.run([f"200|{READY}"], MIGRATE_RC="1", PARTIAL_MIGRATE="1", DOWNGRADE_RC="5",
                PLAN_JSON=BLOCKED_PLAN, **CROSSED)  # fmt: skip
    assert r.returncode == 4, r.stdout
    assert not (dep.fake / "rolled").exists()


def test_a_build_failure_never_touches_the_database(dep: Deploy) -> None:
    r = dep.run([f"200|{READY}"], BUILD_RC="1", **CROSSED)
    assert r.returncode == 1, r.stdout
    calls = dep.docker()
    assert not any("migrate" in c for c in calls), calls
    assert (dep.fake / "rolled").exists()


PREBUILT = {"PREBUILT_IMAGES": "aureon-music:dev aureon-agentic:dev aureon-agentic:dev"}


def test_prebuilt_images_of_the_commit_are_used_instead_of_a_build(dep: Deploy) -> None:
    (dep.logs / "DEPLOY_PREBUILT_ONLY").touch()
    r = dep.run([f"200|{READY}"], PREBUILT_REV=dep.new, **PREBUILT)
    assert r.returncode == 0, r.stdout
    calls = dep.docker()
    assert "compose build --quiet" not in calls
    for img in ("aureon-agentic", "aureon-music"):
        keep = calls.index(f"tag {img}:dev {img}:rollback")
        assert keep < calls.index(f"tag {img}:rel-{dep.new[:12]} {img}:dev"), calls
    assert dep.promoted() == dep.new


def test_images_of_another_commit_are_not_used(dep: Deploy) -> None:
    r = dep.run([f"200|{READY}"], PREBUILT_REV=dep.old, **PREBUILT)
    assert r.returncode == 0, r.stdout
    assert "compose build --quiet" in dep.docker()
    assert not any(c.startswith("tag aureon") and ":rel-" in c for c in dep.docker())


@pytest.mark.parametrize("images", ["", "aureon-agentic:dev"])
def test_prebuilt_only_refuses_to_build(dep: Deploy, images: str) -> None:
    (dep.logs / "DEPLOY_PREBUILT_ONLY").touch()
    r = dep.run([f"200|{READY}"], PREBUILT_REV="", PREBUILT_IMAGES=images)
    assert r.returncode == 3, r.stdout
    assert "no prebuilt images" in r.stdout
    assert not any(
        c.startswith(("compose build", "compose up", "compose run")) for c in dep.docker()
    )
    assert dep.promoted() == dep.old and dep.head() == dep.old


def ps(*rows: tuple[str, str, str, int]) -> str:
    keys = ("Service", "State", "Health", "ExitCode")
    return "\n".join(json.dumps(dict(zip(keys, r, strict=True))) for r in rows)


@pytest.mark.parametrize(
    ("rows", "bad"),
    [
        ([("migrate", "exited", "", 0), ("mount-check", "exited", "", 0)], None),
        ([("coding-mount-check", "exited", "", 0)], None),
        ([("coding-mount-check", "exited", "", 1)], "coding-mount-check"),
        ([("migrate", "running", "", 0)], "migrate"),
        ([("scheduler", "exited", "", 0)], "scheduler"),  # a service that stopped is not done
        ([("coding-worker", "running", "unhealthy", 0)], "coding-worker"),
    ],
)
def test_health_check_accepts_finished_one_shots_only(
    tmp_path: Path, rows: list[tuple[str, str, str, int]], bad: str | None
) -> None:
    out = ps(("api", "running", "healthy", 0), *rows)
    (tmp_path / "ps.json").write_text(out)
    for name, body in (
        ("docker", f"cat {tmp_path}/ps.json"),
        ("curl", '[[ "$*" == *http_code* ]] && printf "{}\\n200"; exit 0'),
    ):
        (tmp_path / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "OPS_ENV_FILE": "/nonexistent"}
    r = subprocess.run(
        ["bash", str(ROOT / "scripts/ops/healthcheck.sh")], env=env, capture_output=True, text=True
    )
    assert r.returncode == (1 if bad else 0), r.stdout + r.stderr
    assert [x.split()[1] for x in r.stdout.splitlines() if x.startswith("BAD")] == [bad] * bool(bad)


def test_unhealthy_rollback_exits_2(dep: Deploy) -> None:
    r = dep.run([f"503|{NOT_READY}"], old=[f"503|{NOT_READY}"])
    assert r.returncode == 2, r.stdout
    assert "ROLLBACK UNHEALTHY" in r.stdout
    assert dep.promoted() == dep.old


# --- deploy-poll.sh: only a healthy rollback is recorded as rolled back -------------------


# The GitHub API as deploy-poll.sh's CI gate sees it (no network): answers from
# $FAKE/gh/<sha>.check-runs.json / <sha>.status.json, else $FAKE/gh/default.*; a missing
# answer is an HTTP error (exit 22, as `curl -f`). "__SHA__" in an answer is the asked SHA.
# Every URL is logged to $FAKE/gh.log.
GH_CURL = r"""#!/usr/bin/env bash
out=/dev/stdout url=""
while (($#)); do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -H|--max-time) shift 2 ;;
    http*) url="$1"; shift ;;
    *) shift ;;
  esac
done
echo "$url" >>"$FAKE/gh.log"
[[ -e "$FAKE/gh/offline" ]] && { echo "curl: (6) Could not resolve host" >&2; exit 6; }
sha="${url#*/commits/}"; sha="${sha%%/*}"
case "$url" in *check-runs*) kind=check-runs ;; *) kind=status ;; esac
for f in "$FAKE/gh/$sha.$kind.json" "$FAKE/gh/default.$kind.json"; do
  [[ -e "$f" ]] && { sed "s/__SHA__/$sha/g" "$f" >"$out"; exit 0; }
done
echo "curl: (22) The requested URL returned error: 404" >&2
exit 22
"""


def _check_runs(sha: str, *runs: tuple[str, str, str | None]) -> str:
    """(name, status, conclusion) check runs for `sha`, ids in order (later = newer)."""
    return json.dumps({
        "total_count": len(runs),
        "check_runs": [
            {"id": i + 1, "name": n, "status": st, "conclusion": c, "head_sha": sha}
            for i, (n, st, c) in enumerate(runs)
        ],
    })  # fmt: skip


def _status(state: str = "pending", total: int = 0) -> str:
    # GitHub's combined status of a commit without legacy statuses: "pending", total_count 0.
    return json.dumps({"state": state, "total_count": total, "statuses": []})


def _gh(fake: Path, sha: str, runs: str, status: str | None = None) -> None:
    gh = fake / "gh"
    gh.mkdir(exist_ok=True)
    (gh / f"{sha}.check-runs.json").write_text(runs)
    (gh / f"{sha}.status.json").write_text(status or _status())


def _poll_setup(tmp: Path, deploy_rc: int, body: str = "") -> Path:
    """A backend checkout whose origin/main holds a stub deploy.sh; returns the checkout."""
    fake, bin_, logs = tmp / "fake", tmp / "bin", tmp / "logs"
    for d in (fake, bin_, logs):
        d.mkdir(exist_ok=True)
    (bin_ / "docker").write_text(DOCKER)
    (bin_ / "docker").chmod(0o755)
    (bin_ / "curl").write_text(GH_CURL)  # CI is green for every commit unless a test says so
    (bin_ / "curl").chmod(0o755)
    if not (fake / "gh" / "default.check-runs.json").exists():
        _gh(fake, "default", _check_runs("__SHA__", ("test", "completed", "success")))
    origin = tmp / "o.git"
    _git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = tmp / "backend"
    _git(tmp, "clone", "-q", str(origin), str(repo))
    _git(repo, "checkout", "-q", "-b", "main")
    (repo / "scripts").mkdir()
    stub = repo / "scripts" / "deploy.sh"
    stub.write_text(f"#!/usr/bin/env bash\n{body}\nexit {deploy_rc}\n")
    stub.chmod(0o755)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "x")
    _git(repo, "push", "-q", "origin", "main")
    return repo


def _poll_run(tmp: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "ops" / "deploy-poll.sh")],
        env={
            **os.environ,
            "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
            "FAKE": str(tmp / "fake"),
            "DEPLOY_LOG_DIR": str(tmp / "logs"),
            "BACKEND_DIR": str(tmp / "backend"),
            "FRONTEND_DIR": str(tmp / "absent"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def _poll(tmp: Path, deploy_rc: int, body: str = "", **env: str) -> list[str]:
    fake = tmp / "fake"
    _poll_setup(tmp, deploy_rc, body)
    r = _poll_run(tmp, **env)
    assert r.returncode == (0 if deploy_rc == 0 else 1), r.stdout + r.stderr
    return [c for c in (fake / "docker.log").read_text().splitlines() if "finish" in c]


def test_poll_records_a_healthy_rollback_as_rolled_back(tmp_path: Path) -> None:
    (finish,) = _poll(tmp_path, 1)
    assert "--status failed" in finish and "--rolled-back" in finish


def test_poll_never_records_an_unhealthy_rollback_as_rolled_back(tmp_path: Path) -> None:
    (finish,) = _poll(tmp_path, 2)
    assert "--status failed" in finish and "--rolled-back" not in finish
    assert "ROLLBACK UNHEALTHY" in finish


def test_poll_records_success(tmp_path: Path) -> None:
    (finish,) = _poll(tmp_path, 0)
    assert "--status succeeded" in finish


# --- deploy-poll.sh: the CI gate (TD-07, docs/ops/test-baseline.md) ----------------------------


class Gate:
    """deploy-poll.sh polled repeatedly against one backend commit and a fake GitHub API."""

    def __init__(self, tmp: Path) -> None:
        self.tmp, self.fake, self.logs = tmp, tmp / "fake", tmp / "logs"
        repo = _poll_setup(tmp, 0, 'touch "$FAKE/deployed"')
        self.sha = _git(repo, "rev-parse", "HEAD")

    def poll(self, **env: str) -> subprocess.CompletedProcess[str]:
        r = _poll_run(self.tmp, **env)
        assert r.returncode == 0, r.stdout + r.stderr  # a held deploy is not a poller failure
        return r

    def answer(self, runs: str, status: str | None = None) -> None:
        _gh(self.fake, self.sha, runs, status)

    @property
    def deployed(self) -> bool:
        return (self.fake / "deployed").exists()

    @property
    def queries(self) -> list[str]:
        log = self.fake / "gh.log"
        return log.read_text().splitlines() if log.exists() else []

    @property
    def log(self) -> str:
        return (self.logs / "deploy.log").read_text()


def test_ci_gate_deploys_a_green_commit_after_asking_github(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    g.poll()
    assert g.deployed
    assert g.queries == [
        f"https://api.github.com/repos/SVSKHD/Aureon_agents_Assembler/commits/{g.sha}"
        "/check-runs?per_page=100",
        f"https://api.github.com/repos/SVSKHD/Aureon_agents_Assembler/commits/{g.sha}/status",
    ]
    assert f"backend: CI gate passed for {g.sha[:12]} (test)" in g.log
    g.poll()  # (the stub deploy.sh records no .deployed-backend) a cached pass is not re-asked
    assert len(g.queries) == 2


def test_ci_gate_blocks_a_red_commit_and_caches_the_verdict(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    g.answer(_check_runs(g.sha, ("test", "completed", "failure")))
    r = g.poll()
    assert not g.deployed
    assert f"CI gate BLOCKED {g.sha[:12]}: failure check runs test=failure" in r.stdout
    assert "override:" in r.stdout and "DEPLOY_SKIP_CI_GATE" in r.stdout
    assert len(g.queries) == 2  # check runs + combined status
    for _ in range(3):  # the poller runs every minute: the cached verdict answers
        g.poll()
    assert len(g.queries) == 2 and not g.deployed
    assert g.log.count("CI gate BLOCKED") == 1
    # A re-run that passes is picked up at the next re-check.
    g.answer(_check_runs(g.sha, ("test", "completed", "failure"), ("test", "completed", "success")))
    g.poll(CI_GATE_RECHECK_SECONDS="0")
    assert g.deployed


def test_ci_gate_waits_for_running_or_missing_checks(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    g.answer(_check_runs(g.sha))  # pushed a moment ago: no check run yet
    r = g.poll()
    assert "pending no CI result yet" in r.stdout or "pending no check run yet for test" in r.stdout
    g.answer(_check_runs(g.sha, ("lint", "completed", "success")))
    assert "pending no check run yet for test" in g.poll(CI_GATE_RECHECK_SECONDS="0").stdout
    g.answer(_check_runs(g.sha, ("test", "in_progress", None)))
    assert "pending running test" in g.poll(CI_GATE_RECHECK_SECONDS="0").stdout
    assert not g.deployed
    g.answer(_check_runs(g.sha, ("test", "completed", "success")))
    g.poll(CI_GATE_RECHECK_SECONDS="0")
    assert g.deployed


def test_ci_gate_honours_a_failed_commit_status(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    g.answer(_check_runs(g.sha, ("test", "completed", "success")), _status("failure", 1))
    assert "failure commit status failure" in g.poll().stdout
    g.answer(_check_runs(g.sha, ("test", "completed", "success")), _status("pending", 1))
    assert "pending commit status pending" in g.poll(CI_GATE_RECHECK_SECONDS="0").stdout
    assert not g.deployed
    g.answer(_check_runs(g.sha, ("test", "completed", "success")), _status("success", 1))
    g.poll(CI_GATE_RECHECK_SECONDS="0")
    assert g.deployed


def test_ci_gate_fails_closed_when_github_cannot_be_read(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    (g.fake / "gh" / "offline").touch()
    r = g.poll()
    assert "error github api request failed: curl: (6) Could not resolve host" in r.stdout
    assert not g.deployed
    (g.fake / "gh" / "offline").unlink()
    (g.fake / "gh" / f"{g.sha}.status.json").unlink(missing_ok=True)
    (g.fake / "gh" / "default.status.json").unlink()
    g.answer(_check_runs(g.sha, ("test", "completed", "success")))
    (g.fake / "gh" / f"{g.sha}.status.json").unlink()  # HTTP 404 on the second request
    assert (
        "error github api request failed: curl: (22)" in g.poll(CI_GATE_RECHECK_SECONDS="0").stdout
    )
    g.answer("not json")
    assert "error unreadable github answer" in g.poll(CI_GATE_RECHECK_SECONDS="0").stdout
    g.answer(json.dumps({"message": "API rate limit exceeded"}))
    assert "error unreadable github answer" in g.poll(CI_GATE_RECHECK_SECONDS="0").stdout
    assert not g.deployed


def test_ci_gate_override_file(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    g.answer(_check_runs(g.sha, ("test", "completed", "failure")))
    skip = g.logs / "DEPLOY_SKIP_CI_GATE"
    skip.write_text("0" * 40 + "\n")  # another commit only: still gated
    g.poll()
    assert not g.deployed
    skip.write_text(g.sha + "\n")
    r = g.poll()
    assert f"CI gate SKIPPED for {g.sha[:12]}" in r.stdout and g.deployed


def test_ci_gate_empty_override_skips_every_commit_without_asking(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    (g.logs / "DEPLOY_SKIP_CI_GATE").touch()
    g.poll()
    assert g.deployed and g.queries == []


def test_ci_gate_only_applies_to_its_targets(tmp_path: Path) -> None:
    g = Gate(tmp_path)
    g.answer(_check_runs(g.sha, ("test", "completed", "failure")))
    g.poll(CI_GATE_TARGETS="frontend")
    assert g.deployed and g.queries == []


def test_ci_gate_is_wired_before_any_deploy() -> None:
    src = (ROOT / "scripts" / "ops" / "deploy-poll.sh").read_text()
    loop = src.split('for t in "${TARGETS[@]}"; do', 1)[1]
    assert loop.index('ci_gate "$name" "$remote" || continue') < loop.index('script="$dir/')
    assert 'CI_GATE_TARGETS="${CI_GATE_TARGETS:-backend}"' in src
    assert 'CI_GATE_SKIP_FILE="$LOG_DIR/DEPLOY_SKIP_CI_GATE"' in src


# A deploy script that reports stages and log lines while it runs, like scripts/deploy.sh.
PROGRESSING = r"""
p="$DEPLOY_LOG_DIR/.deploy-backend.phases"
say() { printf '%s backend %s\n' "$(date -u +%FT%TZ)" "$1" >>"$DEPLOY_LOG_DIR/deploy.log"; }
printf 'stage=pulling|running|%s|\n' "$(date -u +%FT%TZ)" >>"$p"
say "fetching"
printf 'sha=%s\npr=46\n' "$(printf 'a%.0s' {1..40})" >>"$p"
printf 'stage=pulling|succeeded|%s|aaaa\n' "$(date -u +%FT%TZ)" >>"$p"
printf 'stage=building|running|%s|\n' "$(date -u +%FT%TZ)" >>"$p"
say "building image"
sleep 2.5
say "secret in output: Authorization: Bearer ghp_abcdefghijklmnopqrstuvwxyz01234567"
printf 'stage=building|succeeded|%s|\n' "$(date -u +%FT%TZ)" >>"$p"
"""


def test_poll_reports_progress_live_and_once_more_at_the_end(tmp_path: Path) -> None:
    from app.workers import deploy_progress

    _poll(tmp_path, 0, PROGRESSING, PROGRESS_SECONDS="1")
    calls = (tmp_path / "fake" / "docker.log").read_text().splitlines()
    live = [c for c in calls if "exec -T api python -m app.workers.deploy_progress" in c]
    final = [c for c in calls if "run --rm --no-deps -T api python -m app.workers.deploy_progress"
             in c]  # fmt: skip
    assert live and len(final) == 1
    # The final report comes before the deploy is recorded as finished.
    assert calls.index(final[0]) < next(i for i, c in enumerate(calls) if " finish " in c)
    sent = (tmp_path / "fake" / "progress.jsonl").read_text().splitlines()
    docs = [deploy_progress.parse(line.encode()) for line in sent if line]
    assert len(docs) == len(live) + 1
    last = docs[-1]
    assert last.run_id == 17 and last.target == "backend" and last.pr == 46
    assert last.sha == "a" * 40
    assert [(s.name, s.status) for s in last.stages] == [
        ("pulling", "running"), ("pulling", "succeeded"), ("building", "running"),
        ("building", "succeeded"),
    ]  # fmt: skip
    assert last.log is not None and "building image" in last.log
    assert " poll " not in last.log  # only this deploy's own lines
    # A live report saw the deploy mid-way.
    assert any(("building", "running") == (s.name, s.status) and len(d.stages) == 3
               for d in docs for s in d.stages)  # fmt: skip
