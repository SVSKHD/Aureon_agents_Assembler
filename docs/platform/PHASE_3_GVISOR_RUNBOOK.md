# Phase 3: gVisor (runsc) installation runbook

**Status:** prepared, NOT executed. Running it needs the owner's separate approval: it
installs a host package and changes the Docker daemon configuration. Nothing in Phase 3
installed it, restarted Docker or changed `/etc/docker`.

**Why:** untrusted plugins need `runsc`. `SANDBOX_MIN_ISOLATION_UNTRUSTED` can only be `runsc`
(see `app/core/config.py`). Without it, every untrusted plugin is refused with
`isolation_insufficient`. Reviewed plugins can use hardened runc. Installing gVisor does
**not** enable anything by itself:
- The sandbox launcher stays off (profile `sandbox`, `SANDBOX_ENABLED=false`).
- Activating untrusted plugins is a further, separate approval (Phase 4 scope).

Every command that needs root is marked `sudo`. The operator runs them; no Aureon process
has, or gets, root.

## 0. Owner commands (final; run one step at a time)

`scripts/ops/gvisor-owner.sh` performs sections 1–6 below. It never restarts Docker, never
changes the default runtime, and keeps any existing `daemon.json` key (it adds
`runtimes.runsc` only, after `dockerd --validate` accepts the merged file). It asks you to
confirm the gVisor signing-key fingerprint against https://gvisor.dev before it installs
anything.

```bash
cd /srv/projects/Aureon_agents_Assembler          # the deployed checkout (main)
EV=/mnt/spasta-data/backups/gvisor-$(date -u +%Y%m%dT%H%M%SZ)

scripts/ops/gvisor-owner.sh check                  # read-only; must end with "OK"
sudo scripts/ops/gvisor-owner.sh install "$EV"     # apt + daemon.json + systemctl reload docker
scripts/ops/gvisor-owner.sh verify "$EV"           # gVisor boots; runc still default; all up
# then section 5.2 (sandbox suites under runsc)

# if anything is wrong:
sudo scripts/ops/gvisor-owner.sh rollback "$EV"    # restores daemon.json, reloads, removes runsc
```

`check` was run on 2026-12-23 (12:05 UTC) and printed `OK: host matches the runbook`:
- x86_64, kernel 6.8.0-151, Ubuntu 24.04.5, Docker 29.9.2;
- default runtime runc; `daemon.json` absent; no runsc;
- 24 containers running; 26 GB free; `dockerd --validate` available.

The manual steps below remain the reference for what the script does.

## 1. Host compatibility (read-only checks; values observed 2026-12-23)

| Check | Command | Observed | Needed |
|---|---|---|---|
| CPU architecture | `uname -m` | `x86_64` | x86_64 or arm64 |
| Kernel | `uname -r` | `6.8.0-151-generic` | ≥ 4.14.77 (systrap platform: any modern kernel) |
| OS | `. /etc/os-release; echo $PRETTY_NAME` | Ubuntu 24.04.5 LTS (noble) | a Debian/Ubuntu apt host for the steps below |
| Docker Engine | `docker version --format '{{.Server.Version}}'` | 29.9.2 (API 1.56) | ≥ 17.09 |
| Runtimes now | `docker info --format '{{json .Runtimes}}' \| jq 'keys'` | `io.containerd.runc.v2`, `runc` | — |
| Default runtime | `docker info --format '{{.DefaultRuntime}}'` | `runc` | **must stay `runc`** |
| cgroups | `stat -fc %T /sys/fs/cgroup`; `docker info --format '{{.CgroupDriver}} v{{.CgroupVersion}}'` | `cgroup2fs`; systemd v2 | v2 supported |
| `/etc/docker/daemon.json` | `ls -la /etc/docker/` | **absent** | it will be created |
| Live restore | `docker info --format '{{.LiveRestoreEnabled}}'` | `false` | see section 4 |
| KVM (optional platform) | `ls -l /dev/kvm`; `grep -o -m1 -w 'vmx\|svm' /proc/cpuinfo` | present; `svm` (AMD) | not needed; systrap is the default |
| AppArmor userns restriction | `sysctl kernel.apparmor_restrict_unprivileged_userns` | `1` | fine: dockerd runs runsc as root, not rootless |
| Existing runsc | `command -v runsc` | none | — |
| Running containers | `docker ps -q \| wc -l` | 24, all production ones `unless-stopped` | — |
| Free disk | `df -h /` | 26 GB free (87% used) at the 12:05 re-check | runsc is ~50 MB |

Stop if any check differs materially, for example:
- `daemon.json` now exists: merge into it, never overwrite it;
- the default runtime is not runc;
- a non-apt OS.

## 2. Installation (exact commands, gVisor's official apt repository)

```bash
# 2.1 Record the before state (no root needed)
mkdir -p /mnt/spasta-data/backups/gvisor-$(date -u +%Y%m%dT%H%M%SZ) && cd "$_"
docker info --format '{{json .Runtimes}}' > runtimes.before.json
docker ps --format '{{.Names}} {{.Status}}' > containers.before.txt
ls -la /etc/docker/ > etc-docker.before.txt
sudo cp -a /etc/docker/daemon.json daemon.json.before 2>/dev/null || echo "no daemon.json" > daemon.json.absent

# 2.2 The repository and its signing key
sudo apt-get update
sudo apt-get install -y apt-transport-https ca-certificates curl gnupg
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
  | sudo tee /etc/apt/sources.list.d/gvisor.list > /dev/null

# 2.3 The package (installs /usr/bin/runsc and /usr/bin/containerd-shim-runsc-v1)
sudo apt-get update
sudo apt-get install -y runsc
runsc --version
```

## 3. Docker configuration change

`/etc/docker/daemon.json` does not exist today, so it is created with exactly one key. The
default runtime stays runc, so no existing container changes runtime.

```bash
sudo runsc install          # writes {"runtimes":{"runsc":{"path":"/usr/bin/runsc"}}}
sudo cat /etc/docker/daemon.json
```

Expected file (write it by hand instead of `runsc install` if preferred):

```json
{
  "runtimes": {
    "runsc": { "path": "/usr/bin/runsc" }
  }
}
```

Do **not** add these keys:
- `"default-runtime"`;
- `"--network=host"`;
- `"--platform=kvm"`, unless measured later.

Notes:
- **Optional `--oci-seccomp`:** `runtimeArgs: ["--oci-seccomp"]` makes runsc also apply the
  container's OCI seccomp profile (ours: `sandbox/seccomp.json`) inside the sandbox. Without
  it, gVisor's Sentry is the syscall boundary and Docker's profile is not applied.
- **Order of steps:** start without the option. Run the verification in section 5, then
  evaluate adding it as a separate change.

## 4. Applying it: expected service interruption

`runtimes` is one of the daemon options that dockerd reloads on SIGHUP:

```bash
sudo systemctl reload docker      # SIGHUP: re-reads daemon.json, containers keep running
```

- **Expected interruption: none.** A reload does not stop or restart containers, and no
  Aureon service needs restarting (the launcher stays off).
- **Verify the reload took:** `docker info --format '{{json .Runtimes}}' | jq 'keys'` lists
  `runsc`.
- **Do not use `systemctl restart docker`.** With `live-restore` false (today), a daemon
  restart stops all 24 containers. The `unless-stopped` ones come back by themselves, but
  that means about 1–3 minutes of downtime for the API, workers, trading feeds, Postgres,
  Redis, Ollama, KRATOS, OpenSEO and cloudflared-fronted sites. Only fall back to a restart
  if the reload did not register the runtime. Then schedule it outside Indian market hours
  (09:15–15:30 IST, Mon–Fri) and announce it. After a restart, re-check every container's
  health (`docker ps --format '{{.Names}} {{.Status}}'`) against `containers.before.txt`.

## 5. Runtime verification

```bash
# 5.1 gVisor answers (its own kernel, not the host's)
docker run --rm --runtime=runsc --network none alpine:3 dmesg | head -3      # "Starting gVisor..."
docker run --rm --runtime=runsc --network none alpine:3 uname -r             # gVisor's version, not 6.8.0

# 5.2 The sandbox image under runsc, exactly as the launcher starts it
cd /home/svskhd8/work/aureon-phase3    # or the deployed checkout
docker build -f sandbox/Dockerfile -t aureon-sandbox:dev .
SANDBOX_TEST_DOCKER=1 python -m pytest -m sandbox \
  tests/test_sandbox_docker.py tests/test_security_review_sandbox_docker.py -q
```

What to expect from 5.2:
- **Probe:** the launcher's probe reports `runsc`, so jobs run under gVisor (`isolation_used=runsc`).
- **One test flips by design:** `test_modified_artifact_is_refused_before_start` asserts that
  a runsc-only job is refused on a runc-only host. With runsc present that job now runs.
  Update that assertion in the same change that records the installation; it is the
  evidence that the runtime is live.
- **Resource figures:** gVisor emulates cgroupfs and rusage. Check that OOM and pids-limit
  classification still work (the memory and pids tests in `test_sandbox_docker.py`). Where
  a measurement is not reported, the result must say `unknown`, never a fabricated value.
- **No containers left behind:** `docker ps -a --filter label=aureon.sandbox=1` is empty
  afterwards.

```bash
# 5.3 Nothing else changed
docker info --format '{{.DefaultRuntime}}'                       # still runc
docker ps --format '{{.Names}} {{.Status}}' | diff - containers.before.txt   # only uptimes differ
curl -fsS http://127.0.0.1:8000/api/health                       # API healthy
```

## 6. Rollback

The change is one package plus one daemon.json key. Nothing in Aureon depends on runsc
while the launcher is off.

```bash
# 6.1 Remove the runtime from Docker (no container uses it: the launcher is off)
docker ps -a --filter label=aureon.sandbox=1 -q | xargs -r docker rm -f   # only sandbox containers
sudo cp -a daemon.json.before /etc/docker/daemon.json  # if one existed before
sudo rm /etc/docker/daemon.json                         # if none existed before (today's case)
sudo systemctl reload docker
docker info --format '{{json .Runtimes}}' | jq 'keys'   # runsc gone

# 6.2 Remove the package and the repository
sudo apt-get remove -y runsc
sudo rm /etc/apt/sources.list.d/gvisor.list /usr/share/keyrings/gvisor-archive-keyring.gpg
sudo apt-get update
```

After rollback the system is exactly where Phase 3 left it:
- untrusted plugins are refused;
- reviewed plugins (if the launcher is ever enabled) use hardened runc.

## 7. What this runbook does NOT do

- It does not enable the sandbox launcher (`--profile sandbox`), set `SANDBOX_ENABLED=true`,
  or mount the Docker socket anywhere.
- It does not activate any plugin, untrusted or otherwise.
- It does not change the default runtime of any existing container.
- It does not install rootless Docker. That is the other way to remove the remaining SR-09
  risk (the launcher's socket access equals root on the host) and is a separate, larger
  change.
