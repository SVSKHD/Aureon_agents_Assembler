"""Kernel-enforced limits for the storage programs (Landlock + seccomp). x86-64 Linux only.

`files()` limits which paths can be opened, changed or created. `no_new_connections()` forbids
opening any socket, starting any program and looking into other processes, so the Docker, LXD and
D-Bus sockets are out of reach even though the account may use them. Neither can be undone by the
process or by anything it starts.
"""

from __future__ import annotations

import ctypes
import os
import platform
import struct
from typing import Any

EXEC, WRITE, READ, READDIR = 1, 2, 4, 8
RMDIR, RM, MKDIR, MKREG, MKSYM = 16, 32, 128, 256, 4096
REFER, TRUNC = 8192, 16384
ALL = (1 << 15) - 1
RO = READ | READDIR
# One identical set for every writable place: Landlock refuses a rename that would gain rights.
RW = RO | WRITE | RMDIR | RM | MKDIR | MKREG | MKSYM | REFER | TRUNC

# Refused with EPERM. Existing descriptors (the preview listener) keep working.
DENIED = {
    "socket": 41, "connect": 42, "bind": 49, "listen": 50, "socketpair": 53,
    "execve": 59, "execveat": 322, "ptrace": 101, "kill": 62, "tkill": 200,
    "process_vm_readv": 310, "process_vm_writev": 311, "pidfd_open": 434, "pidfd_getfd": 438,
    "io_uring_setup": 425, "io_uring_enter": 426, "io_uring_register": 427,
    "unshare": 272, "setns": 308, "clone3": 435, "mount": 165, "umount2": 166, "pivot_root": 155,
    "chroot": 161, "bpf": 321, "userfaultfd": 323, "perf_event_open": 298, "keyctl": 250,
    "chmod": 90, "fchmod": 91, "fchmodat": 268, "fchmodat2": 452, "chown": 92, "fchown": 93,
    "lchown": 94, "fchownat": 260, "setxattr": 188, "lsetxattr": 189, "fsetxattr": 190,
    "removexattr": 197, "lremovexattr": 198, "fremovexattr": 199,  # Landlock does not cover these
    "add_key": 248, "request_key": 249, "memfd_create": 319,
}  # fmt: skip
ENOSYS_FOR = {"clone3"}  # glibc then falls back to clone, which threads need

libc = ctypes.CDLL(None, use_errno=True)


def _call(nr: int, *args: Any) -> int:
    r = int(libc.syscall(nr, *args))
    if r < 0:
        raise OSError(ctypes.get_errno(), f"system call {nr} failed")
    return r


def supported() -> bool:
    try:
        return platform.machine() == "x86_64" and _call(444, None, 0, 1) >= 3
    except OSError:
        return False


def _no_new_privileges() -> None:
    if libc.prctl(38, 1, 0, 0, 0):
        raise SystemExit("could not give up privileges; not starting")


def files(allowed: dict[str, int]) -> None:
    """Close the whole filesystem except `allowed` (path -> rights, for everything below it)."""
    if not supported():
        raise SystemExit("this kernel cannot enforce the limits; not starting")
    attr = struct.pack("Q", ALL)
    rules = _call(444, attr, len(attr), 0)
    for path, rights in allowed.items():
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        if not os.path.isdir(path):
            rights &= READ | WRITE | EXEC | TRUNC
        _call(445, rules, 1, struct.pack("=Qi", rights, fd), 0)
        os.close(fd)
    _no_new_privileges()
    _call(446, rules, 0)
    os.close(rules)


def no_new_connections() -> None:
    def op(code: int, jt: int, jf: int, k: int) -> bytes:
        return struct.pack("HBBI", code, jt, jf, k)

    load, equal, at_least, ret = 0x20, 0x15, 0x35, 0x06
    kill, errno_, allow = 0x80000000, 0x00050000, 0x7FFF0000
    prog = [
        op(load, 0, 0, 4), op(equal, 1, 0, 0xC000003E), op(ret, 0, 0, kill),  # x86-64 only
        op(load, 0, 0, 0), op(at_least, 0, 1, 0x40000000), op(ret, 0, 0, kill),  # no x32 numbers
    ]  # fmt: skip
    for name, nr in DENIED.items():
        prog += [op(equal, 0, 1, nr), op(ret, 0, 0, errno_ | (38 if name in ENOSYS_FOR else 1))]
    prog.append(op(ret, 0, 0, allow))
    code = ctypes.create_string_buffer(b"".join(prog))
    fprog = struct.pack("HxxxxxxQ", len(prog), ctypes.addressof(code))
    _no_new_privileges()
    if libc.prctl(22, 2, fprog, 0, 0):
        raise SystemExit("could not close the network and programs; not starting")
