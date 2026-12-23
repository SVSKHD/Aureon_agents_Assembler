#!/usr/bin/env bash
# gVisor (runsc) for Aureon's sandbox: the owner runs this by hand, one step at a time.
# Runbook: docs/platform/PHASE_3_GVISOR_RUNBOOK.md. Nothing in Aureon calls this script.
#
#   scripts/ops/gvisor-owner.sh check                    read-only host checks (no root)
#   sudo scripts/ops/gvisor-owner.sh install  EVIDENCE   apt package + daemon.json + reload
#   scripts/ops/gvisor-owner.sh verify   EVIDENCE        runsc answers; nothing else changed
#   sudo scripts/ops/gvisor-owner.sh rollback EVIDENCE   undo install exactly
#
# EVIDENCE is a new or existing directory, e.g. /mnt/spasta-data/backups/gvisor-<UTC stamp>.
#
# Guarantees:
#   - Never restarts Docker. It only reloads it (SIGHUP; containers keep running). If the reload
#     does not register runsc, it stops and says so.
#   - Never changes the default runtime. It adds one key, runtimes.runsc, and keeps every other
#     key of an existing daemon.json. dockerd validates the merged file before the reload.
#   - Does not enable the sandbox launcher, SANDBOX_ENABLED or any plugin.
set -euo pipefail

DAEMON_JSON=/etc/docker/daemon.json
KEYRING=/usr/share/keyrings/gvisor-archive-keyring.gpg
APT_LIST=/etc/apt/sources.list.d/gvisor.list
REPO_URL=https://storage.googleapis.com/gvisor/releases
KEY_URL=https://gvisor.dev/archive.key

die() { echo "STOP: $*" >&2; exit 2; }
say() { printf '%s\n' "$*"; }
need_root() { [[ $(id -u) -eq 0 ]] || die "run this step with sudo"; }
evidence_dir() {
  [[ -n "${1:-}" ]] || die "give an evidence directory (e.g. /mnt/spasta-data/backups/gvisor-$(date -u +%Y%m%dT%H%M%SZ))"
  mkdir -p "$1"
  printf '%s' "$1"
}
runtimes() { docker info --format '{{json .Runtimes}}' | jq -r 'keys[]' | sort | tr '\n' ' '; }

cmd_check() {
  local fail=0
  row() { printf '%-26s %s\n' "$1" "$2"; }
  row "architecture" "$(uname -m)"
  case "$(uname -m)" in x86_64 | aarch64) ;; *) say "  -> unsupported architecture"; fail=1 ;; esac
  row "kernel" "$(uname -r)"
  # shellcheck disable=SC1091
  row "os" "$(. /etc/os-release && echo "$PRETTY_NAME")"
  command -v apt-get >/dev/null || { say "  -> not an apt host: use the runbook by hand"; fail=1; }
  row "docker engine" "$(docker version --format '{{.Server.Version}}')"
  row "default runtime" "$(docker info --format '{{.DefaultRuntime}}')"
  [[ "$(docker info --format '{{.DefaultRuntime}}')" == runc ]] || { say "  -> default runtime is not runc"; fail=1; }
  row "runtimes" "$(runtimes)"
  row "cgroups" "$(docker info --format '{{.CgroupDriver}} v{{.CgroupVersion}}')"
  row "live restore" "$(docker info --format '{{.LiveRestoreEnabled}}')"
  if [[ -e $DAEMON_JSON ]]; then
    row "daemon.json" "present: install will MERGE runtimes.runsc into it"
    jq -e . "$DAEMON_JSON" >/dev/null 2>&1 || { say "  -> daemon.json is not valid JSON"; fail=1; }
    if jq -e '.["default-runtime"] // empty' "$DAEMON_JSON" >/dev/null 2>&1; then
      say "  -> daemon.json sets default-runtime: review by hand"; fail=1
    fi
  else
    row "daemon.json" "absent: install creates it with one key"
  fi
  row "runsc" "$(command -v runsc || echo none)"
  row "running containers" "$(docker ps -q | wc -l)"
  row "free disk (/)" "$(df -h / | awk 'NR==2 {print $4 " free, " $5 " used"}')"
  row "dockerd --validate" "$(dockerd --help 2>/dev/null | grep -q -- '--validate' && echo available || echo missing)"
  if [[ $fail -eq 0 ]]; then say "OK: host matches the runbook"; else say "STOP: resolve the items above first"; fi
  return $fail
}

cmd_install() {
  need_root
  local ev
  ev=$(evidence_dir "${1:-}")
  cmd_check >"$ev/check.before.txt" || { cat "$ev/check.before.txt"; die "host checks failed"; }
  docker info --format '{{json .Runtimes}}' | jq 'keys' >"$ev/runtimes.before.json"
  docker ps --format '{{.Names}} {{.Status}}' | sort >"$ev/containers.before.txt"
  if [[ -e $DAEMON_JSON ]]; then cp -a "$DAEMON_JSON" "$ev/daemon.json.before"; else : >"$ev/daemon.json.absent"; fi
  say "evidence: $ev"

  say "== apt repository and package"
  apt-get update -q
  apt-get install -y -q apt-transport-https ca-certificates curl gnupg
  curl -fsSL "$KEY_URL" | gpg --dearmor --yes -o "$KEYRING"
  gpg --show-keys --with-fingerprint "$KEYRING" | tee "$ev/gvisor-key.txt"
  say "Compare the fingerprint above with the one published at https://gvisor.dev/docs/user_guide/install/"
  read -r -p "Fingerprint matches? Type yes to continue: " ok
  [[ $ok == yes ]] || { rm -f "$KEYRING"; die "key not confirmed; nothing installed"; }
  echo "deb [arch=$(dpkg --print-architecture) signed-by=$KEYRING] $REPO_URL release main" >"$APT_LIST"
  apt-get update -q
  apt-get install -y -q runsc
  runsc --version | tee "$ev/runsc-version.txt"

  say "== daemon.json: add runtimes.runsc only"
  local tmp
  tmp=$(mktemp /etc/docker/.daemon.json.XXXXXX)
  if [[ -e $DAEMON_JSON ]]; then
    jq '.runtimes = ((.runtimes // {}) + {"runsc": {"path": "/usr/bin/runsc"}})' "$DAEMON_JSON" >"$tmp"
  else
    printf '{\n  "runtimes": {\n    "runsc": { "path": "/usr/bin/runsc" }\n  }\n}\n' >"$tmp"
  fi
  dockerd --validate --config-file "$tmp" || { rm -f "$tmp"; die "dockerd rejected the new daemon.json; nothing changed"; }
  chmod 0644 "$tmp"
  mv "$tmp" "$DAEMON_JSON"
  cp -a "$DAEMON_JSON" "$ev/daemon.json.after"

  say "== reload (no restart, containers keep running)"
  systemctl reload docker
  sleep 3
  if ! runtimes | grep -qw runsc; then
    die "dockerd did not register runsc after the reload. Do NOT restart Docker from here; see runbook section 4 (planned restart outside market hours) or run: sudo $0 rollback $ev"
  fi
  [[ "$(docker info --format '{{.DefaultRuntime}}')" == runc ]] || die "default runtime changed; run: sudo $0 rollback $ev"
  say "installed: runtimes now: $(runtimes)"
  say "next: $0 verify $ev"
}

cmd_verify() {
  local ev
  ev=$(evidence_dir "${1:-}")
  local fail=0
  runtimes | grep -qw runsc || { say "runsc is not a Docker runtime"; fail=1; }
  [[ "$(docker info --format '{{.DefaultRuntime}}')" == runc ]] || { say "default runtime is not runc"; fail=1; }
  local kmsg
  kmsg=$(docker run --rm --runtime=runsc --network none alpine:3 dmesg 2>&1 | head -3 || true)
  say "runsc dmesg: $kmsg"
  grep -qi gvisor <<<"$kmsg" || { say "the container did not boot gVisor"; fail=1; }
  say "runsc uname -r: $(docker run --rm --runtime=runsc --network none alpine:3 uname -r) (host: $(uname -r))"
  docker ps --format '{{.Names}} {{.Status}}' | sort >"$ev/containers.after.txt"
  if [[ -e "$ev/containers.before.txt" ]]; then
    local gone
    gone=$(comm -23 <(cut -d' ' -f1 "$ev/containers.before.txt") <(cut -d' ' -f1 "$ev/containers.after.txt"))
    [[ -z $gone ]] || { say "containers missing since install: $gone"; fail=1; }
  fi
  curl -fsS -o /dev/null http://127.0.0.1:8000/api/health || { say "API health check failed"; fail=1; }
  [[ $fail -eq 0 ]] && say "OK: gVisor runs; default runtime runc; all containers still up; API healthy"
  say "Then run the sandbox suites under runsc (runbook section 5.2)."
  return $fail
}

cmd_rollback() {
  need_root
  local ev
  ev=$(evidence_dir "${1:-}")
  docker ps -a --filter label=aureon.sandbox=1 -q | xargs -r docker rm -f
  if [[ -e "$ev/daemon.json.before" ]]; then
    cp -a "$ev/daemon.json.before" "$DAEMON_JSON"
  elif [[ -e "$ev/daemon.json.absent" ]]; then
    rm -f "$DAEMON_JSON"
  else
    die "no daemon.json record in $ev: restore /etc/docker/daemon.json by hand"
  fi
  systemctl reload docker
  sleep 3
  runtimes | grep -qw runsc && die "runsc still registered after the reload"
  apt-get remove -y -q runsc || true
  rm -f "$APT_LIST" "$KEYRING"
  apt-get update -q
  say "rolled back: runtimes now: $(runtimes)"
}

case "${1:-}" in
  check) cmd_check ;;
  install) cmd_install "${2:-}" ;;
  verify) cmd_verify "${2:-}" ;;
  rollback) cmd_rollback "${2:-}" ;;
  *) sed -n '2,10p' "$0"; exit 64 ;;
esac
