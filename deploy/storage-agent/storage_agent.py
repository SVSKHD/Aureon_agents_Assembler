#!/usr/bin/env python3
"""Aureon storage agent: the only program that changes files for the Storage Manager.

Runs on the host as an ordinary user (never root), standard library only, no network.
The API writes requests into `inbox/`; this program scans an allowlist of roots, publishes what
it found in `state/`, and carries out requests. It trusts nothing in a request except the ids:
every item is looked up in its own fresh view of the disk and every rule is checked again here.

Rules (docs/52-storage.md):
- Only paths below a configured root. Paths are opened component by component with O_NOFOLLOW
  from the root's descriptor, so `..`, symlinks and swaps between check and use cannot escape.
- Protected roots (databases, Docker, backups, other apps' libraries) are measured, never changed.
- Credentials are never listed. Recently changed, open, referenced or linked files are protected.
- "trash" is a rename into a trash folder on the same disk: recoverable, frees space only when
  purged. "move" copies SSD -> HDD (throttled), verifies SHA-256, then leaves a link behind.
- Nothing is purged automatically, ever. Expired trash is only marked as expired.
- A folder can be trashed only when every file below it could be trashed on its own.
- Previews: the API asks for one listed item over a local socket and gets a read-only descriptor.
  It never sees the SSD's folders.
- No bulk copying or hashing while a lock in `busy_locks` is held (a reel is being produced).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import glob
import hashlib
import json
import mimetypes
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SECRET_NAMES = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.kdbx", "id_*", "*.ppk",
    "*credential*", "*secret*", "*token*", ".netrc", ".pgpass", "*.sqlite", "*.sqlite3", "*.db",
    "PG_VERSION", "authorized_keys", "known_hosts", "*approvals.json",
)  # fmt: skip
SECRET_DIRS = {".ssh", ".gnupg", ".aws", ".docker", "secrets"}
CODE_DIRS = {".git", "node_modules", ".venv", "venv", "site-packages", "__pycache__"}
ASSET_DIRS = {"src", "public", "assets", "assets3d", "audio", "fonts", "model", "engine"}
TEXT_EXT = {".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".sh", ".md", ".txt", ".html", ".css"}
CATEGORIES = (
    "images", "videos", "audio", "aquakart", "spasta_studio", "ai_assets", "models", "backups",
    "jenkins", "temp", "docker_images", "docker_containers", "docker_volumes", "other",
)  # fmt: skip
ACTIONS = {"trash", "move", "remove_image", "restore", "purge", "config"}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CHUNK = 4 << 20
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(Exception):
    """A rule said no. The text is shown to the person."""


def now() -> datetime:
    return datetime.now(UTC)


def iso(ts: float | datetime | None = None) -> str:
    if ts is None:
        ts = now()
    if not isinstance(ts, datetime):
        ts = datetime.fromtimestamp(ts, UTC)
    return ts.isoformat(timespec="seconds").replace("+00:00", "Z")


def write_json(path: Path, data: Any, mode: int = 0o644) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def matches(name: str, patterns: tuple[str, ...]) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, p.lower()) for p in patterns)


def is_secret(rel: str) -> bool:
    parts = Path(rel).parts
    return any(p in SECRET_DIRS for p in parts) or matches(parts[-1] if parts else "", SECRET_NAMES)


def split_rel(rel: str) -> list[str]:
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") or "\0" in p for p in parts):
        raise Refused("not a valid path")
    return parts


@contextlib.contextmanager
def parent_fd(root: str, rel: str, create: bool = False):  # type: ignore[no-untyped-def]
    """(descriptor of the directory holding `rel`, its last name). Follows no symlink below root."""
    parts = split_rel(rel)
    fd = os.open(root, DIR_FLAGS)
    try:
        for p in parts[:-1]:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(p, 0o755, dir_fd=fd)
            try:
                nxt = os.open(p, DIR_FLAGS, dir_fd=fd)
            except OSError:
                raise Refused("the folder is missing or is a link") from None
            os.close(fd)
            fd = nxt
        yield fd, parts[-1]
    finally:
        os.close(fd)


def media(name: str) -> tuple[str | None, str | None]:
    mt = mimetypes.guess_type(name)[0]
    if mt in ("image/png", "image/jpeg", "image/webp", "image/gif", "image/avif"):
        return mt, "image"
    if mt and mt.startswith("video/"):
        return mt, "video"
    if mt and mt.startswith("audio/"):
        return mt, "audio"
    if Path(name).suffix.lower() in (".txt", ".md", ".log", ".json", ".csv", ".srt", ".py", ".sh"):
        return "text/plain", "text"
    return mt, None


def run(*cmd: str, timeout: float = 60) -> str | None:
    """A fixed command (never built from a request except a validated image id)."""
    try:
        r = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def to_bytes(text: str | None) -> int | None:
    m = re.fullmatch(r"([\d.]+)\s*([kKMGT]?)B?.*", (text or "").strip())
    if not m:
        return None
    return int(float(m[1]) * {"": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}[m[2]])


class Agent:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.base = Path(cfg["state_dir"])
        self.state, self.inbox = self.base / "state", self.base / "inbox"
        self.ops = self.state / "operations"
        self.moved = self.base / "moved"
        self.disks: dict[str, str] = cfg["disks"]
        self.trash_dirs = {k: Path(v) for k, v in cfg["trash_dirs"].items()}
        self.docker = bool(cfg.get("docker", True))
        self.bps = float(cfg.get("copy_mb_per_s", 10)) * 1e6
        self.items: dict[str, dict[str, Any]] = {}
        self.folders: dict[str, dict[str, Any]] = {}
        self.handling = False
        self.touched: set[str] = set()
        self.docker_items: list[dict[str, Any]] = []
        self.docker_sum: dict[str, Any] | None = None
        self.sizes: dict[str, Any] = {}
        self.truncated = False
        self.beat_at = 0.0

    def beat(self) -> None:
        """Keep the overview fresh during long walks and copies, so the agent never looks dead."""
        if time.monotonic() - self.beat_at > 60:
            self.publish_overview()

    def busy(self) -> bool:
        """True while another job holds one of `busy_locks`. Looks only; never takes the lock."""
        held = None
        for p in self.cfg.get("busy_locks", []):
            with contextlib.suppress(OSError):
                ino = os.stat(p).st_ino
                if held is None:
                    held = Path("/proc/locks").read_text().splitlines()
                if any(f":{ino} " in x and "->" not in x for x in held):
                    return True
        return False

    # --- setup and guards -----------------------------------------------------------------

    def check_disks(self) -> None:
        marker = self.cfg.get("hdd_marker")
        if marker and not os.path.isfile(marker):
            raise SystemExit("the HDD is not mounted; refusing to start (no SSD fallback)")
        ssd, hdd = os.stat(self.disks["ssd"]).st_dev, os.stat(self.disks["hdd"]).st_dev
        if self.cfg.get("require_two_disks", True) and ssd == hdd:
            raise SystemExit("the HDD path is on the SSD; refusing to start")

    def setup(self) -> None:
        self.check_disks()
        for d in (self.state, self.ops, self.inbox, self.moved, *self.trash_dirs.values()):
            d.mkdir(parents=True, exist_ok=True)
        for d in self.trash_dirs.values():
            os.chmod(d, 0o700)
        self.lock = open(self.base / "agent.lock", "w")  # held until exit
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another storage agent is already running") from None
        self.sizes = read_json(self.state / "dir-sizes.json", {})
        # An operation interrupted by a crash or reboot is never silently repeated.
        for p in self.ops.glob("*.json"):
            op = read_json(p, {})
            if op.get("state") in ("queued", "running"):
                for i in op.get("items", []):
                    if i["state"] == "queued":
                        i.update(state="skipped", message="the agent restarted; nothing was done")
                op.update(state="partial", finished_at=iso())
                write_json(p, op)

    def config(self) -> dict[str, int]:
        c = {"warn_percent": 80, "critical_percent": 90, "retention_days": 30}
        c.update(read_json(self.state / "config.json", {}))
        return c

    def roots(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()  # an earlier entry wins, so one project can be singled out
        for r in self.cfg["roots"]:
            for path in sorted(glob.glob(r["path"])):
                if os.path.islink(path) or not os.path.isdir(path) or path in seen:
                    continue
                seen.add(path)
                name = os.path.basename(path)
                rid = r["id"] if path == r["path"] else f"{r['id']}:{name}"
                out.append({**r, "id": rid, "path": path, "label": r.get("label") or name})
        return out

    # --- protection -----------------------------------------------------------------------

    def linked_targets(self) -> list[str]:
        """Real paths that a symlink in a watched folder points at (moved or offloaded data)."""
        out = set()
        for d in self.cfg.get("link_dirs", []):
            with contextlib.suppress(OSError), os.scandir(d) as it:
                for e in it:
                    if e.is_symlink():
                        out.add(os.path.realpath(e.path))
        return sorted(out)

    @staticmethod
    def references(path: str) -> set[str]:
        """File names mentioned in a project's own text files."""
        names: set[str] = set()
        budget = 3000
        for d, ds, fs in os.walk(path):
            ds[:] = [x for x in ds if x not in CODE_DIRS and x not in ("out", "frames", "temp")]
            for f in fs:
                p = os.path.join(d, f)
                if os.path.splitext(f)[1].lower() not in TEXT_EXT or budget <= 0:
                    continue
                with contextlib.suppress(OSError):
                    if os.path.getsize(p) <= 512 << 10 and not os.path.islink(p):
                        budget -= 1
                        text = Path(p).read_text(encoding="utf-8", errors="ignore")
                        names.update(re.findall(r"[\w@+-][\w@+.-]*\.\w{2,5}", text))
        return names

    @staticmethod
    def open_files() -> set[tuple[int, int]]:
        out = set()
        for fd in glob.iglob("/proc/[0-9]*/fd/*"):
            with contextlib.suppress(OSError):
                st = os.stat(fd)
                if stat.S_ISREG(st.st_mode):
                    out.add((st.st_dev, st.st_ino))
        return out

    def protection(
        self, root: dict[str, Any], rel: str, st: os.stat_result, refs: set[str],
        links: list[str], opened: set[tuple[int, int]],
    ) -> str | None:  # fmt: skip
        if root["policy"] != "manage":
            return root.get("reason") or "Managed by another service"
        parts = Path(rel).parts
        if any(p in CODE_DIRS for p in parts):
            return "Part of a project's code or packages"
        if root.get("project") and any(p in ASSET_DIRS for p in parts[:-1]):
            return "Project source asset"
        if root.get("project") and parts[-1] in refs:
            return "Referenced by its project"
        full = os.path.join(root["path"], rel)
        for t in links:
            if full == t or full.startswith(t + "/") or t.startswith(full + "/"):
                return "Another folder links to this"
        if (st.st_dev, st.st_ino) in opened:
            return "Open in a running program"
        if st.st_nlink > 1 and not stat.S_ISDIR(st.st_mode):
            return "Shared with another file (hard link)"
        latest = max(st.st_mtime, st.st_ctime if root.get("use_ctime") else 0)
        if stat.S_ISDIR(st.st_mode):  # a folder is as recent, and as busy, as what is inside it
            try:
                latest = max(latest, self.newest_inside(full, opened))
            except OSError:
                return "Part of it cannot be read"
        age = time.time() - latest
        need = float(root.get("min_age_days", 1))
        if age < need * 86400:
            return f"Changed in the last {need:g} day(s)"
        return None

    def newest_inside(self, path: str, opened: set[tuple[int, int]]) -> float:
        """Newest change below `path`; "now" when a file in it is open."""
        newest, n, stack = 0.0, 0, [path]
        while stack:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    n += 1
                    if n % 2000 == 0:
                        time.sleep(0.05)
                        self.beat()
                    st = e.stat(follow_symlinks=False)
                    if (st.st_dev, st.st_ino) in opened:
                        return time.time()
                    newest = max(newest, st.st_mtime)
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        return newest

    # --- scanning -------------------------------------------------------------------------

    @staticmethod
    def item_id(root: str, rel: str) -> str:
        return hashlib.sha256(f"{root}\0{rel}".encode()).hexdigest()[:24]

    def category(self, root: dict[str, Any], name: str) -> str:
        fixed = root.get("category")
        if fixed:
            return str(fixed)
        kind = media(name)[1]
        return {"image": "images", "video": "videos", "audio": "audio"}.get(kind or "", "other")

    def make_item(
        self, root: dict[str, Any], rel: str, st: os.stat_result, size: int | None,
        reason: str | None, detail: str | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        isdir = stat.S_ISDIR(st.st_mode)
        mt, prev = (None, None) if isdir else media(rel)
        actions = [] if reason else ["trash"]
        if not reason and root["disk"] == "ssd" and not isdir:
            actions.append("move")
        return {
            "id": self.item_id(root["id"], rel), "name": os.path.basename(rel),
            "path": os.path.join(root["path"], rel), "root": root["id"], "rel": rel,
            "disk": root["disk"], "category": self.category(root, rel),
            "service": root["service"], "kind": "dir" if isdir else "file", "bytes": size,
            "modified_at": iso(st.st_mtime), "mtime_ns": st.st_mtime_ns, "media_type": mt,
            "preview": prev, "protected": reason is not None, "protect_reason": reason,
            "actions": actions, "detail": detail,
        }  # fmt: skip

    def tree_size(self, path: str) -> int | None:
        """Allocated bytes below `path`; cached for a week, walked gently."""
        st = os.stat(path)
        c = self.sizes.get(path)
        if c and c["m"] == st.st_mtime_ns and time.time() - c["at"] < 7 * 86400:
            return int(c["b"])
        total = n = 0
        stack = [path]
        while stack:
            try:
                with os.scandir(stack.pop()) as it:
                    for e in it:
                        n += 1
                        if n % 2000 == 0:
                            time.sleep(0.05)
                            self.beat()
                        with contextlib.suppress(OSError):
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif not e.is_symlink():
                                total += e.stat(follow_symlinks=False).st_blocks * 512
            except OSError:
                return None  # part of it is unreadable: unknown, not a wrong number
        self.sizes[path] = {"m": st.st_mtime_ns, "at": time.time(), "b": total}
        return total

    def scan_children(
        self, root: dict[str, Any], links: list[str], opened: set[tuple[int, int]],
        items: dict[str, Any],
    ) -> tuple[int, int]:  # fmt: skip
        n = total = 0
        with os.scandir(root["path"]) as it:
            for e in sorted(it, key=lambda x: x.name):
                if e.is_symlink() or is_secret(e.name):
                    continue
                st = e.stat(follow_symlinks=False)
                isdir = stat.S_ISDIR(st.st_mode)
                size = self.tree_size(e.path) if isdir else st.st_size
                why = self.protection(root, e.name, st, set(), links, opened)
                item = self.make_item(root, e.name, st, size, why)
                items[item["id"]] = item
                n, total = n + 1, total + (size or 0)
        return n, total

    def walk(
        self, root: dict[str, Any], rel: str, refs: set[str], links: list[str],
        opened: set[tuple[int, int]], items: dict[str, Any], folders: dict[str, Any],
        seen: list[int],
    ) -> tuple[int, int, str | None]:  # fmt: skip
        """List one folder and everything below it: (files, bytes, why it cannot be trashed)."""
        full = os.path.join(root["path"], rel) if rel else root["path"]
        minimum, limit = int(root.get("min_bytes", 100_000)), int(root.get("limit", 15000))
        here = os.lstat(full)
        files = total = 0
        block: str | None = None
        with os.scandir(full) as it:
            entries = sorted(it, key=lambda x: x.name)
        for e in entries:
            sub = f"{rel}/{e.name}" if rel else e.name
            if e.is_symlink():
                block = block or "Contains a link to another place"
                continue
            if e.is_dir(follow_symlinks=False):
                if e.name in CODE_DIRS:
                    block = block or "Contains a project's code or packages"
                elif e.name in SECRET_DIRS:
                    block = block or "Contains files that are never listed"
                else:
                    try:
                        n, b, why = self.walk(root, sub, refs, links, opened, items, folders, seen)
                    except OSError:
                        n, b, why = 0, 0, "Part of it cannot be read"
                    files, total, block = files + n, total + b, block or why
                continue
            if is_secret(sub):
                block = block or "Contains files that are never listed"
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                block = block or "Part of it cannot be read"
                continue
            if not stat.S_ISREG(st.st_mode):
                block = block or "Contains something that is not a regular file"
                continue
            files, total = files + 1, total + st.st_size
            seen[0] += 1
            if seen[0] % 2000 == 0:
                time.sleep(0.05)
                self.beat()
            if seen[0] > limit:
                self.truncated, block = True, block or "Too many files to check"
                continue
            why = self.protection(root, sub, st, refs, links, opened)
            if why:
                block = block or f"Contains a protected file: {e.name} ({why.lower()})"
            if st.st_size >= minimum:
                item = self.make_item(root, sub, st, st.st_size, why)
                items[item["id"]] = item
        own: str | None = None
        if root["policy"] != "manage":
            own = root.get("reason") or "Managed by another service"
        elif not rel:
            own = "A library's top folder"
        elif root.get("project") and any(p in ASSET_DIRS for p in Path(rel).parts):
            own = "Project source asset"
        elif here.st_dev != os.lstat(root["path"]).st_dev:
            own = "It is a different mount"
        elif any(full == t or full.startswith(t + "/") or t.startswith(full + "/") for t in links):
            own = "Another folder links to this"
        elif time.time() - here.st_mtime < float(root.get("min_age_days", 1)) * 86400:
            own = f"Changed in the last {float(root.get('min_age_days', 1)):g} day(s)"
        folder = self.make_item(root, rel or ".", here, total, own or block)
        folder.update(folder=rel, files=files, rel=rel, path=full)
        if not rel:
            folder["name"] = root["label"]
        folders[folder["id"]] = folder
        return files, total, own if root["policy"] != "manage" else block or (own if rel else None)

    def scan(self, only: set[str] | None = None) -> None:
        """Look at every library, or again at just the ones an operation touched."""
        # Built aside and swapped in, so a preview during a scan still finds its item.
        items: dict[str, dict[str, Any]] = {}
        folders: dict[str, dict[str, Any]] = {}
        if only is None:
            self.truncated = False
        else:
            items = {k: v for k, v in self.items.items() if v["root"] not in only}
            folders = {k: v for k, v in self.folders.items() if v["root"] not in only}
        links, opened = self.linked_targets(), self.open_files()
        for root in self.roots():
            kind = root.get("listing")
            if kind == "none" or (only is not None and root["id"] not in only):
                continue
            try:
                if kind == "children":
                    n, size = self.scan_children(root, links, opened, items)
                    top = self.make_item(root, ".", os.lstat(root["path"]), size, "A library")
                    top.update(folder="", files=n, rel="", path=root["path"], name=root["label"])
                    folders[top["id"]] = top
                else:
                    refs = self.references(root["path"]) if root.get("project") else set()
                    self.walk(root, "", refs, links, opened, items, folders, [0])
            except OSError as exc:
                print(f"scan {root['id']}: {type(exc).__name__}", file=sys.stderr)
        self.items, self.folders = items, folders
        write_json(self.state / "dir-sizes.json", self.sizes)
        self.publish_items()

    def shortcuts(self) -> list[dict[str, str]]:
        have = {(f["root"], f["rel"]) for f in self.folders.values()}
        rows = [c for c in self.cfg.get("shortcuts", []) if (c["root"], c["path"]) in have]
        return [{k: c[k] for k in ("label", "root", "path")} for c in rows]

    def publish_items(self) -> None:
        write_json(
            self.state / "inventory.json",
            {"generated_at": iso(), "truncated": self.truncated,
             "items": [*self.items.values(), *self.docker_items],
             "folders": [*self.folders.values()], "shortcuts": self.shortcuts()},
        )  # fmt: skip

    # --- Docker (read-only listing) -------------------------------------------------------

    def rollback_ids(self) -> set[str]:
        """Image ids that a pre-deploy record names as a tagged version: kept for rollback."""
        out = set()
        for pat in self.cfg.get("image_records", []):
            for p in glob.glob(pat):
                with contextlib.suppress(OSError):
                    for line in Path(p).read_text().splitlines():
                        if "<none>" not in line:
                            out.update(re.findall(r"\b[0-9a-f]{12}\b", line))
        return out

    def docker_rows(self, *cmd: str) -> list[dict[str, Any]] | None:
        out = run("docker", *cmd, "--format", "{{json .}}", timeout=120)
        return None if out is None else [json.loads(x) for x in out.splitlines() if x.strip()]

    def scan_docker(self) -> None:
        if not self.docker:
            return
        raw = run("docker", "system", "df", "-v", "--format", "{{json .}}", timeout=300)
        used = run("sh", "-c", "docker ps -aq | xargs -r docker inspect -f '{{.Image}}'")
        if raw is None or used is None:
            return  # keep the last good listing
        df, inuse, held = json.loads(raw), set(used.split()), self.rollback_ids()
        notes = read_json(self.state / "volume-notes.json", {})
        items = []

        def add(kind: str, cat: str, key: str, name: str, size: str | None, why: str | None,
                detail: str | None, created: str | None, acts: list[str]) -> None:  # fmt: skip
            items.append({
                "id": self.item_id(kind, key), "name": name, "path": key, "root": "docker",
                "rel": key, "disk": "ssd", "category": cat, "service": "Docker", "kind": kind,
                "bytes": to_bytes(size), "modified_at": created, "mtime_ns": None,
                "media_type": None, "preview": None, "protected": why is not None,
                "protect_reason": why, "actions": acts, "detail": detail,
            })  # fmt: skip

        for i in df.get("Images") or []:
            iid = i["ID"] if i["ID"].startswith("sha256:") else "sha256:" + i["ID"]
            tag = f"{i['Repository']}:{i['Tag']}"
            why = None
            busy = str(i.get("Containers")) not in ("0", "N/A")
            if busy or any(u.startswith(iid) for u in inuse):
                why = "Used by a container"
            elif i["Repository"] != "<none>":
                why = "Tagged image (current or rollback version)"
            elif iid[7:19] in held:
                why = "Earlier release kept for rollback"
            add("image", "docker_images", iid, "untagged image" if "<none>" in tag else tag,
                i.get("UniqueSize") or i.get("Size"), why, f"Created {i.get('CreatedSince')}",
                None, [] if why else ["remove_image"])  # fmt: skip
        for c in df.get("Containers") or []:
            add("container", "docker_containers", c["ID"], c["Names"], c.get("Size"),
                "Containers are managed by their service", c.get("Status"), None, [])  # fmt: skip
        for v in df.get("Volumes") or []:
            links = str(v.get("Links", "0"))
            why = "In use" if links not in ("0", "N/A") else "Kept for your review"
            add("volume", "docker_volumes", v["Name"], v["Name"][:12] if len(v["Name"]) == 64
                else v["Name"], v.get("Size"), why, notes.get(v["Name"]), None, [])  # fmt: skip
        self.docker_items = items
        rows = {r["Type"]: to_bytes(r["Size"]) for r in self.docker_rows("system", "df") or []}
        self.docker_sum = {
            "images_bytes": rows.get("Images"), "build_cache_bytes": rows.get("Build Cache"),
            "volumes_bytes": rows.get("Local Volumes"), "containers_bytes": rows.get("Containers"),
        }  # fmt: skip

    # --- overview, history, duplicates ----------------------------------------------------

    def smart(self, drive: str | None) -> str | None:
        if not drive:
            return None
        out = run("busctl", "get-property", "org.freedesktop.UDisks2",
                  f"/org/freedesktop/UDisks2/drives/{drive}",
                  "org.freedesktop.UDisks2.Drive.Ata", "SmartFailing", timeout=10)  # fmt: skip
        return {"b false": "ok", "b true": "failing"}.get((out or "").strip())

    def disk_info(self) -> list[dict[str, Any]]:
        out = []
        for did, mount in self.disks.items():
            s = os.statvfs(mount)
            total, free, avail = (x * s.f_frsize for x in (s.f_blocks, s.f_bfree, s.f_bavail))
            used = total - free
            out.append({
                "id": did, "label": did.upper(), "mount": mount, "total_bytes": total,
                "used_bytes": used, "available_bytes": avail, "reserved_bytes": free - avail,
                "percent": round(100 * used / max(1, used + avail), 1),
                "health": self.smart(self.cfg.get("drives", {}).get(did)),
            })  # fmt: skip
        return out

    def consumers(self) -> list[dict[str, Any]]:
        out = []
        for r in self.roots():
            self.poll()
            size = self.tree_size(r["path"])
            write_json(self.state / "dir-sizes.json", self.sizes)
            out.append({"id": r["id"], "label": r["label"], "service": r["service"],
                        "disk": r["disk"], "category": r.get("category") or "other",
                        "bytes": size, "protected": r["policy"] != "manage",
                        "note": None if size is not None else "Not readable"})  # fmt: skip
        for m in self.cfg.get("container_dirs", []):  # databases: measured inside their container
            txt = run("docker", "exec", m["container"], "du", "-sk", m["path"], timeout=30)
            size = int(txt.split()[0]) * 1024 if txt and txt.split()[0].isdigit() else None
            out.append({"id": "c:" + m["container"], "label": m["label"], "service": m["service"],
                        "disk": m["disk"], "category": "other", "bytes": size, "protected": True,
                        "note": "Live data. Never changed from here."})  # fmt: skip
        return out

    def publish_overview(self, consumers: list[dict[str, Any]] | None = None) -> None:
        self.beat_at = time.monotonic()
        disks, cfg, path = self.disk_info(), self.config(), self.state / "overview.json"
        old = read_json(path, {})
        hist = old.get("history", [])
        last = hist[-1]["at"] if hist else ""
        if last < iso(now() - timedelta(hours=1)):
            hist += [{"at": iso(), "disk": d["id"], "used_bytes": d["used_bytes"]} for d in disks]
        alerts = []
        for d in disks:
            for level in ("critical", "warning"):
                line = cfg["critical_percent" if level == "critical" else "warn_percent"]
                if d["percent"] >= line:
                    alerts.append({"disk": d["id"], "level": level,
                                   "message": f"{d['label']} {d['percent']:g}% full"})  # fmt: skip
                    break
            if d["health"] == "failing":
                alerts.append({"disk": d["id"], "level": "critical",
                               "message": f"{d['label']} reports a SMART failure"})  # fmt: skip
        cons = old.get("consumers", []) if consumers is None else consumers
        write_json(path, {"generated_at": iso(), "disks": disks, "consumers": cons,
                          "history": hist[-2 * 24 * 180:], "alerts": alerts, "config": cfg,
                          "docker": self.docker_sum or old.get("docker")})  # fmt: skip

    def duplicates(self) -> None:
        cache_p = self.state / "hashes.json"
        cache, new, budget, partial = read_json(cache_p, {}), {}, 2 << 30, False
        by_size: dict[int, list[dict[str, Any]]] = {}
        for i in self.items.values():
            if i["kind"] == "file" and i["bytes"] >= 1 << 20:
                by_size.setdefault(i["bytes"], []).append(i)
        groups: dict[str, list[str]] = {}
        for size, same in sorted(by_size.items(), reverse=True):
            if len(same) < 2:
                continue
            for i in same:
                self.poll()  # a person's request never waits for the hashing
                key = f"{i['path']}|{size}|{i['mtime_ns']}"
                h = cache.get(key)
                if h is None:
                    if budget < size or self.busy():
                        partial = True
                        continue
                    budget -= size
                    try:
                        h = self.hash_file(i["path"], 1e8 if i["disk"] == "ssd" else self.bps * 3)
                    except OSError:
                        continue
                new[key] = h
                groups.setdefault(h, []).append(i["id"])
        write_json(cache_p, new)
        out = [{"sha256": h, "bytes": self.items[ids[0]]["bytes"], "ids": ids}
               for h, found in groups.items()
               if len(ids := [x for x in found if x in self.items]) > 1]  # fmt: skip
        out.sort(key=lambda g: -g["bytes"] * (len(g["ids"]) - 1))
        write_json(self.state / "duplicates.json",
                   {"scanned_at": iso(), "partial": partial, "groups": out[:500]})  # fmt: skip

    def hash_file(self, path: str, bps: float) -> str:
        h, t = hashlib.sha256(), time.monotonic()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with open(fd, "rb") as f:
            while x := f.read(CHUNK):
                h.update(x)
                t = self.pace(t, len(x), bps)
        return h.hexdigest()

    def pace(self, t: float, n: int, bps: float) -> float:
        self.beat()
        t = max(t, time.monotonic() - 1) + n / bps
        time.sleep(max(0.0, t - time.monotonic()))
        return t

    # --- actions --------------------------------------------------------------------------

    def recheck(self, iid: str, action: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The item as it is on disk right now, or Refused."""
        it = self.items.get(iid) or self.folders.get(iid)
        if it is None:
            raise Refused("no longer in the library; scan again")
        root = next((r for r in self.roots() if r["id"] == it["root"]), None)
        if root is None:
            raise Refused("its folder is not managed")
        if is_secret(it["rel"]):
            raise Refused("credentials are never changed")
        with parent_fd(root["path"], it["rel"]) as (fd, name):
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                raise Refused("already gone") from None
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise Refused("not a regular file or folder")
        if st.st_dev != os.stat(root["path"]).st_dev:
            raise Refused("it is a different mount")
        if st.st_mtime_ns != it["mtime_ns"] or (it["kind"] == "file" and st.st_size != it["bytes"]):
            raise Refused("it changed since the scan")
        refs = self.references(root["path"]) if root.get("project") else set()
        links, opened = self.linked_targets(), self.open_files()
        if "folder" in it:  # look at every file below it again
            now_there: dict[str, Any] = {}
            try:
                self.walk(root, it["rel"], refs, links, opened, {}, now_there, [0])
                why = now_there[iid]["protect_reason"]
            except (OSError, KeyError):
                why = "Part of it cannot be read"
        else:
            why = self.protection(root, it["rel"], st, refs, links, opened)
        if why:
            raise Refused(why)
        if action not in self.make_item(root, it["rel"], st, it["bytes"], None)["actions"]:
            raise Refused("this action is not available for it")
        return it, root

    def do_trash(self, iid: str, op: dict[str, Any]) -> tuple[int, str | None]:
        it, root = self.recheck(iid, "trash")
        tid = uuid.uuid4().hex
        tdir = self.trash_dirs[root["disk"]]
        rec = {
            "id": tid, "name": it["name"], "original_path": it["path"], "root": root["id"],
            "rel": it["rel"], "disk": root["disk"], "bytes": it["bytes"], "deleted_at": iso(),
            "deleted_by": op["requested_by"],
        }  # fmt: skip
        write_json(tdir / f"{tid}.json", rec, 0o600)  # the record first: never an orphan file
        try:
            with parent_fd(root["path"], it["rel"]) as (fd, name):
                os.rename(name, str(tdir / f"{tid}.data"), src_dir_fd=fd)
        except OSError as exc:
            (tdir / f"{tid}.json").unlink()
            raise Refused(f"could not be moved to the trash ({exc.strerror})") from None
        self.items.pop(iid, None)
        self.folders.pop(iid, None)
        self.touched.add(root["id"])
        return 0, "in the trash; space is freed when you purge it"

    def trash_records(self) -> dict[str, tuple[Path, dict[str, Any]]]:
        out = {}
        for d in self.trash_dirs.values():
            for p in d.glob("*.json"):
                rec = read_json(p)
                if rec and os.path.lexists(d / f"{rec['id']}.data"):
                    out[rec["id"]] = (d, rec)
        return out

    def publish_trash(self) -> None:
        days = self.config()["retention_days"]
        rows = []
        for _, r in self.trash_records().values():
            exp = datetime.fromisoformat(r["deleted_at"]) + timedelta(days=days)
            rows.append({k: r[k] for k in ("id", "name", "original_path", "bytes", "deleted_at",
                                           "deleted_by", "disk")}
                        | {"expires_at": iso(exp), "expired": exp <= now()})  # fmt: skip
        rows.sort(key=lambda r: r["deleted_at"], reverse=True)
        write_json(self.state / "trash.json", {"items": rows, "retention_days": days})

    def do_restore(self, tid: str, _: dict[str, Any]) -> tuple[int, str | None]:
        d, rec = self.trash_records().get(tid, (None, None))
        if d is None or rec is None:
            raise Refused("not in the trash")
        root = next((r for r in self.roots() if r["id"] == rec["root"]), None)
        if root is None or root["policy"] != "manage":
            raise Refused("its original folder no longer exists")
        with parent_fd(root["path"], rec["rel"], create=True) as (fd, name):
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(str(d / f"{tid}.data"), name, dst_dir_fd=fd)
            else:
                raise Refused("something else is at the original location now")
        (d / f"{tid}.json").unlink()
        self.touched.add(root["id"])
        return 0, "restored"

    def do_purge(self, tid: str, _: dict[str, Any]) -> tuple[int, str | None]:
        d, rec = self.trash_records().get(tid, (None, None))
        if d is None or rec is None or not re.fullmatch(r"[0-9a-f]{32}", tid):
            raise Refused("not in the trash")
        data = d / f"{tid}.data"
        if data.is_dir() and not data.is_symlink():
            import shutil

            size = self.tree_size(str(data)) or 0
            shutil.rmtree(data)  # fd-based and symlink-safe on Linux
        else:
            size = data.lstat().st_blocks * 512
            data.unlink()
        (d / f"{tid}.json").unlink()
        return size, "deleted permanently"

    def do_move(self, iid: str, _: dict[str, Any]) -> tuple[int, str | None]:
        if self.busy():
            raise Refused("a reel is being produced; move it when that has finished")
        it, root = self.recheck(iid, "move")
        self.check_disks()
        s = os.statvfs(self.disks["hdd"])
        if s.f_bavail * s.f_frsize - it["bytes"] < float(self.cfg.get("hdd_keep_gb", 50)) * 1e9:
            raise Refused("the HDD would have too little free space")
        dest_root = self.moved / re.sub(r"[^\w.-]", "_", root["id"])
        dest_root.mkdir(exist_ok=True)
        with (
            parent_fd(root["path"], it["rel"]) as (sfd, name),
            parent_fd(str(dest_root), it["rel"], create=True) as (dfd, dname),
        ):
            part = f".{dname}.{uuid.uuid4().hex}.part"
            src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=sfd)
            try:
                st = os.fstat(src)
                out = os.open(part, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                              dir_fd=dfd)  # fmt: skip
                try:
                    h, t = hashlib.sha256(), time.monotonic()
                    while x := os.read(src, CHUNK):
                        h.update(x)
                        view = memoryview(x)
                        while view:
                            view = view[os.write(out, view) :]
                        os.fdatasync(out)
                        t = self.pace(t, len(x), self.bps)
                    os.posix_fadvise(out, 0, 0, os.POSIX_FADV_DONTNEED)
                    os.lseek(out, 0, os.SEEK_SET)
                    v = hashlib.sha256()
                    while x := os.read(out, CHUNK):
                        v.update(x)
                        t = self.pace(t, len(x), self.bps * 3)
                    if v.digest() != h.digest():
                        raise Refused("the copy did not match; the original was kept")
                    end = os.stat(name, dir_fd=sfd, follow_symlinks=False)
                    if (end.st_ino, end.st_size, end.st_mtime_ns) != (
                        st.st_ino, st.st_size, st.st_mtime_ns,
                    ):  # fmt: skip
                        raise Refused("it changed while copying; the original was kept")
                    os.fchmod(out, stat.S_IMODE(st.st_mode))
                    os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))
                    try:
                        os.stat(dname, dir_fd=dfd, follow_symlinks=False)
                    except FileNotFoundError:
                        os.rename(part, dname, src_dir_fd=dfd, dst_dir_fd=dfd)
                    else:
                        raise Refused("a moved copy with this name already exists")
                except BaseException:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(part, dir_fd=dfd)
                    raise
                finally:
                    os.close(out)
            finally:
                os.close(src)
            link = f".{name}.{uuid.uuid4().hex}.link"
            os.symlink(str(dest_root / it["rel"]), link, dir_fd=sfd)
            os.replace(link, name, src_dir_fd=sfd, dst_dir_fd=sfd)
        self.items.pop(iid, None)
        self.touched.update((root["id"], "moved"))
        return st.st_blocks * 512, "moved to the HDD; a link keeps the old path working"

    def do_remove_image(self, iid: str, _: dict[str, Any]) -> tuple[int | None, str | None]:
        self.scan_docker()
        it = next((i for i in self.docker_items if i["id"] == iid), None)
        if it is None or it["kind"] != "image":
            raise Refused("no longer listed")
        if it["protected"] or not re.fullmatch(r"sha256:[0-9a-f]{12,64}", it["path"]):
            raise Refused(it["protect_reason"] or "not a valid image id")
        if run("docker", "image", "rm", it["path"], timeout=120) is None:  # never --force
            raise Refused("Docker refused to remove it")
        self.docker_items = [i for i in self.docker_items if i["id"] != iid]
        return None, "removed"

    # --- requests -------------------------------------------------------------------------

    def handle(self, path: Path) -> None:
        req: dict[str, Any] = {}
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with open(fd, "rb") as f:
                if os.fstat(f.fileno()).st_uid not in self.cfg["request_uids"]:
                    raise Refused("request from an unknown account")
                req = json.loads(f.read(1 << 20))
            if not UUID_RE.fullmatch(str(req["id"])) or path.stem != req["id"]:
                raise Refused("bad request id")
            if req["action"] not in ACTIONS or (self.ops / f"{req['id']}.json").exists():
                raise Refused("unknown or repeated request")
        except (OSError, ValueError, KeyError, TypeError, Refused) as exc:
            print(f"request {path.name} refused: {exc}", file=sys.stderr)
            path.unlink(missing_ok=True)
            return
        path.unlink()
        if req["action"] == "config":
            c = {k: int(req["config"][k]) for k in ("warn_percent", "critical_percent",
                                                    "retention_days")}  # fmt: skip
            if 50 <= c["warn_percent"] < c["critical_percent"] <= 99 and c["retention_days"] >= 1:
                write_json(self.state / "config.json", c)
                self.publish_trash()
                self.publish_overview()
            return
        ids = [str(i["id"]) for i in req["items"]][:200]
        op = {
            "id": req["id"], "action": req["action"], "state": "running",
            "requested_by": str(req["requested_by"])[:200], "created_at": req["created_at"],
            "finished_at": None, "estimated_bytes": int(req.get("estimated_bytes") or 0),
            "actual_bytes": None,
            "items": [{"id": str(i["id"]), "name": str(i.get("name"))[:300],
                       "path": str(i.get("path"))[:2000], "state": "queued", "message": None}
                      for i in req["items"][:200]],
        }  # fmt: skip
        out = self.ops / f"{op['id']}.json"
        write_json(out, op)
        fn = getattr(self, f"do_{op['action']}")  # one of ACTIONS, checked above
        freed: int | None = 0
        before = os.statvfs("/") if op["action"] == "remove_image" else None
        for row, iid in zip(op["items"], ids, strict=True):
            try:
                got, msg = fn(iid, op)
                freed = None if got is None or freed is None else freed + got
                row.update(state="done", message=msg)
            except Refused as exc:
                row.update(state="skipped", message=str(exc))
            except Exception as exc:
                row.update(state="failed", message=type(exc).__name__)
            write_json(out, op)
        if before is not None:  # shared layers: only the disk itself knows
            time.sleep(float(self.cfg.get("settle_s", 5)))
            after = os.statvfs("/")
            freed = max(0, (after.f_bavail - before.f_bavail) * after.f_frsize)
        states = {r["state"] for r in op["items"]}
        op["state"] = "done" if states == {"done"} else "partial" if "done" in states else "failed"
        op.update(finished_at=iso(), actual_bytes=freed)
        # The lists first: whoever sees "done" and reads them again must find the change.
        self.publish_trash()
        self.scan(self.touched)
        self.touched = set()
        write_json(out, op)
        with open(self.state / "audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(op) + "\n")
        self.publish_overview()

    def poll(self) -> None:
        if self.handling:
            return
        self.handling = True
        try:
            for p in sorted(self.inbox.glob("*.json"), key=lambda x: x.name):
                self.handle(p)
        finally:
            self.handling = False

    # --- previews -------------------------------------------------------------------------

    def open_item(self, iid: str) -> int:
        """A read-only descriptor of one listed, previewable file."""
        it = self.items.get(iid)
        root = next((r for r in self.roots() if it and r["id"] == it["root"]), None)
        if it is None or root is None or not it["preview"] or is_secret(it["rel"]):
            raise Refused("not available")
        with parent_fd(root["path"], it["rel"]) as (fd, name):
            out = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                          dir_fd=fd)  # fmt: skip
        if not stat.S_ISREG(os.fstat(out).st_mode):
            os.close(out)
            raise Refused("not a regular file")
        return out

    def answer(self, c: socket.socket) -> None:
        c.settimeout(5)
        cred = c.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        if struct.unpack("3i", cred)[1] not in self.cfg["request_uids"]:
            return
        iid = c.recv(64).decode("ascii", "replace").strip()
        try:
            fd = self.open_item(iid)
        except (OSError, Refused):
            c.sendall(b"no")
            return
        try:
            socket.send_fds(c, [b"ok"], [fd])
        finally:
            os.close(fd)

    def serve_previews(self) -> None:
        path = self.base / "preview.sock"
        path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        os.chmod(path, 0o666)  # noqa: S103 - who may use it is checked by account, in answer()
        srv.listen(16)

        def loop() -> None:
            while True:
                c, _ = srv.accept()
                with c, contextlib.suppress(OSError):
                    self.answer(c)

        threading.Thread(target=loop, daemon=True, name="previews").start()

    def refresh(self) -> None:
        self.publish_overview()  # disks first: sizing every folder can take many minutes
        self.scan_docker()
        self.scan()
        self.publish_trash()
        self.publish_overview(self.consumers())
        self.duplicates()

    def daemon(self) -> None:
        self.serve_previews()
        beat = scan = 0.0
        while True:
            self.check_disks()
            if time.monotonic() - beat > 60 or not beat:
                self.publish_overview()
                beat = time.monotonic()
            if not scan or time.monotonic() - scan > float(self.cfg.get("scan_hours", 6)) * 3600:
                self.refresh()
                scan = time.monotonic()
            self.poll()
            time.sleep(2)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    ap.add_argument("--once", action="store_true", help="one refresh and one poll, then exit")
    a = ap.parse_args()
    agent = Agent(json.loads(Path(a.config).read_text()))
    agent.setup()
    if a.once:
        agent.refresh()
        agent.poll()
    else:
        agent.daemon()


if __name__ == "__main__":
    main()
