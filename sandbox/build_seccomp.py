"""Generate sandbox/seccomp.json from the vendored moby default profile (deterministic).

    python sandbox/build_seccomp.py           # rewrite sandbox/seccomp.json
    python sandbox/build_seccomp.py --check   # exit 1 if the committed file is stale

Upstream: moby/moby tag docker-v29.9.2, vendor/github.com/moby/profiles/seccomp/default.json
(sha256 785b2429264afba4d594320337cb17f144f3c7d51585f9805eef72e28f4f9334), Apache License
2.0, see sandbox/vendor/LICENSE.moby-profiles. This file is a modified version of that
profile; the modifications are listed below and applied by `build()`.

Modifications (every one tightens the profile; nothing is ever added to an allow rule):

1. Every capability-conditional rule (`includes.caps`) is removed. The sandbox drops ALL
   capabilities, so Docker would skip them anyway; removing them means an accidental
   `CapAdd` can never re-open bpf, clone with namespace flags, clone3, fanotify_init, the
   new mount API, mount/umount/umount2, perf_event_open, quotactl, setns, sethostname,
   setdomainname, syslog, unshare (CAP_SYS_ADMIN), open_by_handle_at (CAP_DAC_READ_SEARCH),
   reboot (CAP_SYS_BOOT), chroot (CAP_SYS_CHROOT), init/finit/delete_module
   (CAP_SYS_MODULE), acct (CAP_SYS_PACCT), ptrace/process_vm_*/kcmp/pidfd_getfd/
   process_madvise (CAP_SYS_PTRACE), iopl/ioperm (CAP_SYS_RAWIO), settimeofday/stime/
   clock_settime (CAP_SYS_TIME), vhangup (CAP_SYS_TTY_CONFIG), mbind/set_mempolicy
   (CAP_SYS_NICE), bpf (CAP_BPF), perf_event_open (CAP_PERFMON).
2. The kernel >= 4.8 rule that allows ptrace, process_vm_readv and process_vm_writev to
   EVERY container is removed (no debugging or cross-process memory access in a sandbox).
3. Removed from the base allow list: memfd_create and memfd_secret (anonymous executable
   files would sidestep the noexec tmpfs), execveat (fd-based exec), name_to_handle_at (the
   handle half of open_by_handle_at), fanotify_mark, and the legacy AIO calls io_setup,
   io_submit, io_cancel, io_destroy, io_getevents, io_pgetevents(_time64) (unused by
   CPython; kernel attack surface). io_uring_* and userfaultfd are not in the upstream
   allow list; they are denied explicitly below.
4. personality: only PER_LINUX (0x0) and the query value (0xffffffff) stay allowed; the
   upstream UNAME26 and PER_LINUX32 variants are dropped.
5. socket: only AF_UNIX (1), AF_INET (2) and AF_INET6 (10) may be created (upstream allows
   every family below AF_ALG, including AF_NETLINK and AF_PACKET). The container has no
   network interface but loopback (NetworkMode none).
6. clone (without namespace flags; the upstream mask rule) is kept unconditionally, and
   clone3 always fails with ENOSYS (38) so glibc falls back to clone, whose flags seccomp
   can inspect (clone3 passes them in memory, which seccomp cannot read).
7. An explicit `SCMP_ACT_ERRNO` (EPERM) rule documents the syscalls that must never run in
   the sandbox (`DENY` below). The default action already refuses them; the explicit rule
   keeps them refused even if the default action were ever relaxed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
UPSTREAM = HERE / "vendor" / "moby-seccomp-default.docker-v29.9.2.json"
UPSTREAM_SHA256 = "785b2429264afba4d594320337cb17f144f3c7d51585f9805eef72e28f4f9334"
OUTPUT = HERE / "seccomp.json"

REMOVE_FROM_BASE = frozenset(
    {
        "memfd_create",
        "memfd_secret",
        "execveat",
        "name_to_handle_at",
        "fanotify_mark",
        "io_setup",
        "io_submit",
        "io_cancel",
        "io_destroy",
        "io_getevents",
        "io_pgetevents",
        "io_pgetevents_time64",
    }
)
PERSONALITY_ALLOWED = (0x0, 0xFFFFFFFF)
SOCKET_FAMILIES = (1, 2, 10)  # AF_UNIX, AF_INET, AF_INET6
CLONE3_ENOSYS = 38
EPERM = 1

DENY = (
    # debugging / cross-process memory
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "process_madvise",
    "kcmp",
    "pidfd_getfd",
    # kernel keyrings
    "keyctl",
    "add_key",
    "request_key",
    # kernel programmability and monitoring
    "bpf",
    "perf_event_open",
    "userfaultfd",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "io_setup",
    "io_submit",
    "io_cancel",
    "io_destroy",
    "io_getevents",
    "io_pgetevents",
    "io_pgetevents_time64",
    "fanotify_init",
    "fanotify_mark",
    "lookup_dcookie",
    "syslog",
    # namespaces and mounts
    "unshare",
    "setns",
    "mount",
    "umount",
    "umount2",
    "mount_setattr",
    "move_mount",
    "open_tree",
    "fsopen",
    "fsconfig",
    "fsmount",
    "fspick",
    "pivot_root",
    "chroot",
    # file handles (container breakout class)
    "open_by_handle_at",
    "name_to_handle_at",
    # kernel modules, kexec, reboot, swap, accounting
    "init_module",
    "finit_module",
    "delete_module",
    "create_module",
    "kexec_load",
    "kexec_file_load",
    "reboot",
    "swapon",
    "swapoff",
    "acct",
    "quotactl",
    "quotactl_fd",
    # raw hardware and clocks
    "iopl",
    "ioperm",
    "settimeofday",
    "stime",
    "clock_settime",
    "clock_settime64",
    "vhangup",
    # exec from memory / by fd
    "memfd_create",
    "memfd_secret",
    "execveat",
    # obsolete or legacy interfaces
    "uselib",
    "nfsservctl",
    "sysfs",
    "_sysctl",
    "ustat",
    "vm86",
    "vm86old",
    "get_kernel_syms",
    "query_module",
    # LSM self-attribute changes, hostname
    "lsm_set_self_attr",
    "sethostname",
    "setdomainname",
)


def _load_upstream() -> dict[str, Any]:
    raw = UPSTREAM.read_bytes()
    if hashlib.sha256(raw).hexdigest() != UPSTREAM_SHA256:
        raise SystemExit(f"{UPSTREAM} does not match the pinned upstream sha256")
    profile: dict[str, Any] = json.loads(raw)
    return profile


def build() -> dict[str, Any]:
    src = _load_upstream()
    out: dict[str, Any] = {
        "defaultAction": src["defaultAction"],
        "defaultErrnoRet": src["defaultErrnoRet"],
        "archMap": copy.deepcopy(src["archMap"]),
        "syscalls": [],
    }
    assert out["defaultAction"] == "SCMP_ACT_ERRNO", "upstream default action changed"
    rules: list[dict[str, Any]] = out["syscalls"]
    for rule in src["syscalls"]:
        r = copy.deepcopy(rule)
        inc = r.get("includes") or {}
        exc = r.get("excludes") or {}
        names = set(r["names"])
        if inc.get("caps"):
            continue  # (1) capability-conditional allow
        if inc.get("minKernel") and names & {"ptrace", "process_vm_readv", "process_vm_writev"}:
            continue  # (2)
        if names == {"personality"} or names == {"socket"}:
            continue  # (4)/(5) replaced below
        if names == {"clone3"}:
            continue  # (6) replaced below
        if names == {"clone"}:
            # (6) keep the namespace-flag mask, unconditionally (we never have the caps)
            exc.pop("caps", None)
            if exc:
                r["excludes"] = exc
            else:
                r.pop("excludes", None)
            rules.append(r)
            continue
        if r.get("action") == "SCMP_ACT_ALLOW" and not r.get("args") and not inc and not exc:
            r["names"] = [n for n in r["names"] if n not in REMOVE_FROM_BASE]  # (3)
        rules.append(r)
    for value in PERSONALITY_ALLOWED:
        rules.append(
            {
                "names": ["personality"],
                "action": "SCMP_ACT_ALLOW",
                "args": [{"index": 0, "value": value, "op": "SCMP_CMP_EQ"}],
                "comment": "aureon: PER_LINUX and the query value only",
            }
        )
    for family in SOCKET_FAMILIES:
        rules.append(
            {
                "names": ["socket"],
                "action": "SCMP_ACT_ALLOW",
                "args": [{"index": 0, "value": family, "op": "SCMP_CMP_EQ"}],
                "comment": "aureon: AF_UNIX, AF_INET, AF_INET6 only",
            }
        )
    rules.append(
        {
            "names": ["clone3"],
            "action": "SCMP_ACT_ERRNO",
            "errnoRet": CLONE3_ENOSYS,
            "comment": "aureon: ENOSYS so glibc falls back to clone (flags inspectable)",
        }
    )
    rules.append(
        {
            "names": sorted(set(DENY)),
            "action": "SCMP_ACT_ERRNO",
            "errnoRet": EPERM,
            "comment": "aureon: never allowed in the plugin sandbox",
        }
    )
    _check(out)
    return out


def allowed_names(profile: dict[str, Any]) -> set[str]:
    return {
        n for r in profile["syscalls"] if r.get("action") == "SCMP_ACT_ALLOW" for n in r["names"]
    }


def _check(profile: dict[str, Any]) -> None:
    allowed = allowed_names(profile)
    leaked = allowed & set(DENY)
    assert not leaked, f"denied syscalls still allowed: {sorted(leaked)}"
    for r in profile["syscalls"]:
        assert not (r.get("includes") or {}).get("caps"), "capability rule left"
        assert not (r.get("excludes") or {}).get("caps"), "capability exclusion left"


def render(profile: dict[str, Any]) -> str:
    return json.dumps(profile, indent=1, sort_keys=False) + "\n"


def main(argv: list[str]) -> int:
    text = render(build())
    if "--check" in argv:
        if not OUTPUT.exists() or OUTPUT.read_text() != text:
            print(f"{OUTPUT} is stale: run python sandbox/build_seccomp.py", file=sys.stderr)
            return 1
        return 0
    OUTPUT.write_text(text)
    print(f"wrote {OUTPUT} sha256={hashlib.sha256(text.encode()).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
