"""compose.yaml hardening (docs/16-production-hardening.md): asserted on the parsed file, and
with `docker compose config` when the docker CLI is installed."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.yaml"
ONE_SHOTS = {"mount-check", "coding-mount-check", "migrate"}
WORKERS = {
    "scheduler",
    "dhan-feed",
    "market-live",
    "research-worker",
    "coding-worker",
    "imaging-worker",
    "github-webhook-worker",
    "music-worker",
    "studio-worker",
    "studio-creative",
    "orchestrator-worker",
}


@pytest.fixture(scope="module")
def services() -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(COMPOSE.read_text())  # SafeLoader resolves `<<:` merge keys
    svcs: dict[str, dict[str, Any]] = data["services"]
    return svcs


def test_expected_services_and_profiles_kept(services: dict[str, dict[str, Any]]) -> None:
    assert set(services) == {
        "api", "redis", "docker-proxy", "migrate", "sandbox-launcher", *ONE_SHOTS, *WORKERS
    }  # fmt: skip
    profiles = {n: tuple(s.get("profiles", ())) for n, s in services.items()}
    assert profiles["imaging-worker"] == ("imaging",)
    assert profiles["coding-worker"] == ("coding",)
    assert profiles["dhan-feed"] == ("dhan",)
    assert profiles["market-live"] == ("dhan",)
    assert profiles["research-worker"] == ("research",)
    assert profiles["github-webhook-worker"] == ("github",)
    assert profiles["music-worker"] == ("music",)
    assert profiles["studio-worker"] == ("studio",)
    assert profiles["studio-creative"] == ("studio-creative",)
    assert profiles["orchestrator-worker"] == ("orchestrator",)
    assert profiles["sandbox-launcher"] == ("sandbox",)
    for core in ("api", "redis", "scheduler", "docker-proxy", "migrate", "mount-check"):
        assert profiles[core] == (), core


def test_only_the_api_publishes_and_only_on_loopback(services: dict[str, dict[str, Any]]) -> None:
    published = {n: s["ports"] for n, s in services.items() if s.get("ports")}
    assert published == {"api": ["127.0.0.1:8000:8000"]}
    assert all("expose" not in s for s in services.values())
    text = COMPOSE.read_text()
    assert "0.0.0.0" not in text
    assert "network_mode: host" not in text


def test_restart_policies(services: dict[str, dict[str, Any]]) -> None:
    for name, s in services.items():
        want = "no" if name in ONE_SHOTS else "unless-stopped"
        assert s.get("restart") == want, name


# The docker-socket-proxy image renders haproxy.cfg into its own config dir at every start, so
# its root fs cannot be read-only (a tmpfs there would hide the template). Nothing else may opt out.
WRITABLE_ROOT = {"docker-proxy"}


def test_hardening_on_every_service(services: dict[str, dict[str, Any]]) -> None:
    for name, s in services.items():
        assert s.get("read_only") is (name not in WRITABLE_ROOT), name
        assert s.get("cap_drop") == ["ALL"], name
        assert "no-new-privileges:true" in s.get("security_opt", []), name
        assert "cap_add" not in s and not s.get("privileged"), name
        assert s.get("mem_limit") and s.get("cpus"), name
        opts = s["logging"]["options"]
        assert s["logging"]["driver"] == "json-file" and opts["max-size"] and opts["max-file"], name
        if name not in ("mount-check", "coding-mount-check"):
            assert s.get("tmpfs"), name


def test_healthchecks(services: dict[str, dict[str, Any]]) -> None:
    for name, s in services.items():
        if name in ONE_SHOTS:
            continue
        hc = s.get("healthcheck")
        assert hc and hc.get("test") and not hc.get("disable"), name
    for w in WORKERS:
        assert services[w]["healthcheck"]["test"][:4] == [
            "CMD",
            "python",
            "-m",
            "app.workers.healthcheck",
        ]
    assert "/api/health" in " ".join(services["api"]["healthcheck"]["test"])


def test_start_order(services: dict[str, dict[str, Any]]) -> None:
    def deps(name: str) -> dict[str, str]:
        return {k: v["condition"] for k, v in services[name].get("depends_on", {}).items()}

    assert deps("redis") == {"mount-check": "service_completed_successfully"}
    assert deps("migrate") == {"redis": "service_healthy"}
    assert deps("api") == {
        "mount-check": "service_completed_successfully",
        "redis": "service_healthy",
        "migrate": "service_completed_successfully",
    }
    for w in WORKERS:
        assert deps(w)["api"] == "service_healthy", w
        assert deps(w)["migrate"] == "service_completed_successfully", w
    # The coding worker also waits for its own mount gate (repos dir + HDD worktrees writable).
    assert deps("coding-worker")["coding-mount-check"] == "service_completed_successfully"
    assert "coding-mount-check" not in deps("api")  # never blocks the API


def test_coding_mount_check_is_scoped_and_unprivileged(services: dict[str, dict[str, Any]]) -> None:
    gate = services["coding-mount-check"]
    assert tuple(gate.get("profiles", ())) == ("coding",)
    assert gate["network_mode"] == "none"
    assert gate["user"] == "10001"  # the workers' uid: the check is what the worker can write
    worker_mounts = [v for v in services["coding-worker"]["volumes"] if isinstance(v, dict)]
    for v in worker_mounts:
        assert v in gate["volumes"], v  # same binds, so the gate checks what the worker gets


def test_no_docker_socket_except_the_read_only_proxy(services: dict[str, dict[str, Any]]) -> None:
    for name, s in services.items():
        mounts = [str(v) for v in s.get("volumes", [])]
        if name == "docker-proxy":
            assert mounts == ["/var/run/docker.sock:/var/run/docker.sock:ro"]
            env = s["environment"]
            assert env["POST"] == "0" and env["EXEC"] == "0"
        elif name == "sandbox-launcher":
            # Phase 3: the ONE narrowly scoped launcher (app/sandbox/launcher.py builds and
            # asserts every container config itself; token-authenticated, 3 endpoints). The
            # socket is read-write, so everything around it is pinned: no ports, no env file,
            # only the internal sandbox network, fail-closed socket group, seccomp read-only.
            assert sorted(mounts) == sorted(
                [
                    "/var/run/docker.sock:/var/run/docker.sock",
                    "./sandbox/seccomp.json:/app/sandbox/seccomp.json:ro",
                ]
            )
            assert "ports" not in s and "env_file" not in s
            assert s["networks"] == ["aureon-sandbox"]
            assert s["group_add"] == ["${DOCKER_SOCKET_GID:-65534}"]
            assert s["profiles"] == ["sandbox"]
        else:
            assert not any("docker.sock" in m for m in mounts), name


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
def test_docker_compose_config_validates(tmp_path: Path) -> None:
    for f in ("compose.yaml", ".env.example"):
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / ".env").write_text((ROOT / ".env.example").read_text())
    profiles = ["--profile", "imaging", "--profile", "coding", "--profile", "dhan"]
    profiles += ["--profile", "research", "--profile", "github", "--profile", "music"]
    profiles += ["--profile", "orchestrator", "--profile", "sandbox"]
    r = subprocess.run(
        ["docker", "compose", *profiles, "config", "-q"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if r.returncode != 0 and "Cannot connect" in r.stderr:
        pytest.skip("docker daemon required for config")
    assert r.returncode == 0, r.stderr


def test_network_isolation(services: dict[str, dict[str, Any]]) -> None:
    def nets(name: str) -> set[str]:
        return set(services[name].get("networks", []))

    # Only the API shares a network with the Docker proxy (container env holds every secret).
    assert nets("docker-proxy") == {"aureon-docker"}
    assert {n for n in services if "aureon-docker" in nets(n)} == {"api", "docker-proxy"}
    net = yaml.safe_load(COMPOSE.read_text())["networks"]["aureon-docker"]
    assert net["internal"] is True
    # The coding worker runs model-patched test code: no Redis, no Docker proxy.
    assert nets("coding-worker") == {"private-ai"}
    assert services["mount-check"]["network_mode"] == "none"


# --- Phase 22 (docs/24-production-integration.md) -----------------------------------------

HOST_CPUS = 4  # the server: a 4-core box shared with Postgres and Ollama (outside compose)
CORE_MEM_BUDGET = 4 * 1024**3  # always-on services together (no profile)


def _mem_bytes(v: str) -> int:
    units = {"k": 1024, "m": 1024**2, "g": 1024**3}
    v = str(v).strip().lower()
    return int(float(v[:-1]) * units[v[-1]]) if v[-1] in units else int(v)


def test_every_service_incl_phase_17_18_workers_is_supervised(
    services: dict[str, dict[str, Any]],
) -> None:
    # The webhook worker (Phase 17) and the coding worker, which also runs the self-repair
    # loop (Phase 18), are restarted, health-checked and ordered like every other worker.
    for name in ("github-webhook-worker", "coding-worker"):
        s = services[name]
        assert s["restart"] == "unless-stopped"
        assert s["healthcheck"]["test"][3] == "app.workers.healthcheck"
        assert s["depends_on"]["api"]["condition"] == "service_healthy"
    assert services["coding-worker"]["command"] == ["python", "-m", "app.workers.coding"]
    src = (ROOT / "app" / "workers" / "coding.py").read_text()
    # code tasks, repairs and git ops (which hold the token in a git child's env)
    assert "repair_loop(" in src and "git_loop(" in src
    assert src.count("async with HEAVY_MODEL_LOCK") == 3
    assert services["github-webhook-worker"]["command"][-1] == "app.workers.github_webhooks"


def test_resource_caps_and_budget(services: dict[str, dict[str, Any]]) -> None:
    core_mem, core_cpu = 0, 0.0
    for name, s in services.items():
        cpus, mem = float(s["cpus"]), _mem_bytes(s["mem_limit"])
        assert 0 < cpus <= HOST_CPUS - 1, name  # always leave a core for Postgres/Ollama
        assert 0 < mem <= 10 * 1024**3, name
        if not s.get("profiles") and s.get("restart") == "unless-stopped":
            core_mem += mem
            core_cpu += cpus
    assert core_mem <= CORE_MEM_BUDGET, core_mem
    assert core_cpu <= HOST_CPUS, core_cpu
    # The two heavy workers are opt-in and single-instance (fixed container names).
    for heavy in ("imaging-worker", "coding-worker"):
        assert services[heavy].get("profiles"), heavy
        assert services[heavy]["container_name"]
        assert "deploy" not in services[heavy]  # no replicas


def test_migrate_reads_the_migrator_url_from_its_own_env_file(
    services: dict[str, dict[str, Any]],
) -> None:
    env_files = services["migrate"]["env_file"]
    assert {"path": ".env.migrate", "required": False} in env_files
    for name, s in services.items():
        if name != "migrate":
            assert ".env.migrate" not in str(s.get("env_file")), name
    # The scheduler sees the HDD read-only (backup status for alerts), nothing else does new.
    vols = services["scheduler"]["volumes"]
    assert vols[0]["read_only"] is True and vols[0]["target"] == "/mnt/spasta-data"


def test_music_worker_is_opt_in_bounded_and_unpublished(
    services: dict[str, dict[str, Any]],
) -> None:
    s = services["music-worker"]
    assert s["build"]["target"] == "music"
    assert s["image"].startswith("aureon-music:")
    assert s["command"] == ["python", "-m", "app.workers.music"]
    assert set(s["networks"]) == {"aureon", "private-ai"}  # Redis + Postgres, no Docker proxy
    assert "ports" not in s and s["pids_limit"] == 256
    assert s["tmpfs"] == ["/tmp:size=1g"] and s["mem_limit"] == "2g" and s["cpus"] == "2.0"
    assert s["volumes"][0]["target"] == "/mnt/spasta-data"
    assert "read_only" not in s["volumes"][0]  # writes the library, previews and renders
    dockerfile = (ROOT / "Dockerfile").read_text()
    stage = dockerfile.split("FROM runtime AS music", 1)[1]
    assert "--no-install-recommends ffmpeg" in stage and "rm -rf /var/lib/apt/lists/*" in stage
    assert 'CMD ["python", "-m", "app.workers.music"]' in stage
    assert stage.index("USER aureon") > stage.index("apt-get install")


def test_orchestrator_worker_is_opt_in_and_like_the_research_worker(
    services: dict[str, dict[str, Any]],
) -> None:
    # Phase 1 stabilization: defined, not activated (a COMPOSE_PROFILES change enables it).
    s, research = services["orchestrator-worker"], services["research-worker"]
    assert s["command"] == ["python", "-m", "app.workers.orchestrator"]
    assert s["image"] == research["image"] == "aureon-agentic:${IMAGE_TAG:-dev}"
    # Phase 3: + the internal network it shares only with the sandbox launcher
    assert set(s["networks"]) == {"aureon", "private-ai", "aureon-sandbox"}
    assert "ports" not in s and "volumes" not in s  # no data root, no Docker socket
    assert s["env_file"] == research["env_file"] == ".env"
    assert s["healthcheck"]["test"][-2:] == ["--max-age", "300"]
    src = (ROOT / "app" / "workers" / "orchestrator.py").read_text()
    assert "touch_heartbeat_file" in src  # the healthcheck has a file to read


def test_studio_creative_runner_gets_nothing_of_aureon(services: dict[str, dict[str, Any]]) -> None:
    # A model runs commands in it: no settings, no shared network, no media but its spool folder.
    s = services["studio-creative"]
    assert s["env_file"] == [{"path": ".env.creative", "required": False}]
    assert s["environment"] == {"CREATIVE_DIR": "/creative"}
    assert s["networks"] == ["aureon-creative"]
    assert [n for n, x in services.items() if "aureon-creative" in x.get("networks", [])] == [
        "studio-creative"
    ]
    (mount,) = s["volumes"]
    assert mount["target"] == "/creative" and mount["source"].endswith("/creative")
    assert mount["bind"] == {"create_host_path": False}
    assert "ports" not in s and s["pids_limit"] == 512 and s["cpu_shares"] == 128
    stage = (ROOT / "Dockerfile").read_text().split("FROM music AS studio-creative", 1)[1]
    assert "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" in stage
    assert stage.index("USER aureon") > stage.index("npm install")


def test_studio_motion_runner_reaches_nothing() -> None:
    # It runs scripts from outside: no network, no settings, no media (docs/60-studio-motion.md).
    text = (ROOT / "deploy" / "compose.studio-motion.yaml").read_text()
    ((name, s),) = yaml.safe_load(text)["services"].items()
    assert name == "studio-motion" and s["network_mode"] == "none"
    assert not {"env_file", "networks", "ports", "cap_add", "privileged", "depends_on"} & set(s)
    assert set(s["environment"]) == {"MOTION_DIR", "STUDIO_ENGINE_DIR", "STUDIO_ENGINE_BROWSER"}
    spool, jobs, page = s["volumes"]
    assert spool["source"].endswith("/motion") and spool["target"] == "/motion"
    # A mount of its own: a link in its place would lead the worker's tidying into the media.
    assert jobs["source"] == spool["source"] + "/jobs" and jobs["target"] == "/motion/jobs"
    assert page["target"] == "/opt/studio-engine" and page["read_only"] is True
    assert all(v["bind"] == {"create_host_path": False} for v in (spool, jobs, page))
    assert s["read_only"] is True and s["cap_drop"] == ["ALL"] and s["tmpfs"]
    assert s["security_opt"] == ["no-new-privileges:true"] and s["pids_limit"] == 256
    assert s["memswap_limit"] == s["mem_limit"] and s["cpu_shares"] == 128


def test_extra_compose_files_keep_the_servers_override() -> None:
    # With COMPOSE_FILE set, Compose loads only what it names: without the server's override the API
    # loses the Postgres network (docs/54-studio.md, "Extra compose files").
    pages = [*(ROOT / "deploy").glob("*.yaml"), *(ROOT / "docs").glob("*.md")]
    values = [v for p in pages for v in re.findall(r"COMPOSE_FILE=(\S+)", p.read_text())]
    assert len(values) >= 3
    for value in values:
        assert value.split(":")[:2] == ["compose.yaml", "compose.override.yaml"], value


def test_studio_workers_cannot_use_swap(services: dict[str, dict[str, Any]]) -> None:
    # Swap is on the disk that OpenSEO and the databases' logs depend on.
    low = {n: s for n, s in services.items() if s.get("cpu_shares")}
    assert "studio-worker" in low
    for name, s in low.items():
        assert s["memswap_limit"] == s["mem_limit"], name
