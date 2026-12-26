"""Storage Manager: reads what the host agent published and files requests for it.

The API changes no file here. Its only write is one JSON request in the agent's inbox; the
agent (deploy/storage-agent) checks every rule again before it acts. Plans live in Redis, belong
to one admin, expire, and run once.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.storage_settings import StorageSettings

CATEGORY_LABELS = {
    "images": "Images", "videos": "Videos", "audio": "Music and voiceovers",
    "aquakart": "Aquakart media", "spasta_studio": "Spasta Studio",
    "ai_assets": "AI-generated assets", "models": "AI models", "backups": "Backups and archives",
    "jenkins": "Jenkins artifacts", "temp": "Temporary files and caches",
    "docker_images": "Docker images", "docker_containers": "Docker containers",
    "docker_volumes": "Docker volumes", "other": "Other",
}  # fmt: skip
PUBLIC = (
    "id", "name", "path", "root", "disk", "category", "service", "kind", "bytes", "modified_at",
    "media_type", "preview", "protected", "protect_reason", "actions", "detail", "folder", "files",
)  # fmt: skip
TEXT_PREVIEW_BYTES = 64 << 10
_cache: dict[str, tuple[int, int, Any]] = {}


class StorageError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def load(cfg: StorageSettings, name: str) -> Any:
    """A state file, parsed once per version. None when the agent has not written it."""
    path = cfg.STORAGE_MANAGER_DIR / "state" / name
    try:
        st = path.stat()
        hit = _cache.get(str(path))
        if hit and hit[:2] == (st.st_mtime_ns, st.st_ino):
            return hit[2]
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if name != "operations":
        _cache[str(path)] = (st.st_mtime_ns, st.st_ino, data)
    return data


def agent_state(cfg: StorageSettings) -> dict[str, Any]:
    data = load(cfg, "overview.json")
    if not data:
        return {"state": "missing", "generated_at": None, "age_seconds": None}
    age = max(0, int(time.time() - datetime.fromisoformat(data["generated_at"]).timestamp()))
    return {
        "state": "ok" if age <= cfg.STORAGE_AGENT_MAX_AGE_SECONDS else "stale",
        "generated_at": data["generated_at"], "age_seconds": age,
    }  # fmt: skip


def overview(cfg: StorageSettings) -> dict[str, Any]:
    d = load(cfg, "overview.json") or {}
    return {
        "agent": agent_state(cfg), "disks": d.get("disks", []),
        "consumers": d.get("consumers", []), "history": d.get("history", []),
        "alerts": d.get("alerts", []), "docker": d.get("docker"),
        "config": d.get("config")
        or {"warn_percent": 80, "critical_percent": 90, "retention_days": 30},
    }  # fmt: skip


def public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in PUBLIC}


def inventory(cfg: StorageSettings) -> dict[str, Any]:
    return load(cfg, "inventory.json") or {"items": [], "truncated": False}


def items(cfg: StorageSettings, f: dict[str, Any]) -> dict[str, Any]:
    inv = inventory(cfg)
    q = (f.get("q") or "").strip().lower()
    days = f.get("unused_days")
    cut = None if days is None else datetime.now(UTC) - timedelta(days=days)

    def keep(i: dict[str, Any]) -> bool:
        if q and q not in i["name"].lower() and q not in i["path"].lower():
            return False
        if any(f.get(k) and i[k] != f[k] for k in ("disk", "root", "service")):
            return False
        if f.get("state") and i["protected"] != (f["state"] == "protected"):
            return False
        if f.get("min_bytes") is not None and (i["bytes"] is None or i["bytes"] < f["min_bytes"]):
            return False
        return cut is None or bool(
            i["modified_at"] and datetime.fromisoformat(i["modified_at"]) < cut
        )

    rows = [i for i in inv["items"] if keep(i)]
    counts = {c: [0, 0] for c in CATEGORY_LABELS}
    for i in rows:
        counts[i["category"]][0] += 1
        counts[i["category"]][1] += i["bytes"] or 0
    if f.get("category"):
        rows = [i for i in rows if i["category"] == f["category"]]
    key = {
        "size": lambda i: (i["bytes"] if i["bytes"] is not None else -1, i["name"]),
        "modified": lambda i: (i["modified_at"] or "", i["name"]),
        "name": lambda i: (i["name"].lower(), i["path"]),
    }[f["sort"]]
    rows.sort(key=key, reverse=f["order"] == "desc")
    page = rows[f["offset"] : f["offset"] + f["limit"]]
    return {
        "items": [public(i) for i in page], "total": len(rows),
        "total_bytes": sum(i["bytes"] or 0 for i in rows), "truncated": bool(inv["truncated"]),
        "categories": [{"id": c, "label": CATEGORY_LABELS[c], "count": n, "bytes": b}
                       for c, (n, b) in counts.items()],
    }  # fmt: skip


def find(cfg: StorageSettings, iid: str) -> dict[str, Any] | None:
    return next((i for i in inventory(cfg)["items"] if i["id"] == iid), None)


def folder(
    cfg: StorageSettings, root: str | None, path: str, limit: int, offset: int
) -> dict[str, Any]:
    """One level of the scanned tree. Without a root: the libraries themselves."""
    inv = inventory(cfg)
    every = inv.get("folders", [])
    if root is None:
        tops = sorted((f for f in every if f["rel"] == ""), key=lambda f: f["name"].lower())
        return {
            "root": None, "label": None, "path": "", "current": None,
            "folders": [public(f) for f in tops],
            "items": [], "total": 0, "shortcuts": inv.get("shortcuts", []),
            "truncated": bool(inv["truncated"]),
        }  # fmt: skip
    current = next((f for f in every if f["root"] == root and f["rel"] == path), None)
    if current is None:
        raise StorageError(404, "not_found", "no such folder in the last scan")

    label = next((f["name"] for f in every if f["root"] == root and f["rel"] == ""), root)

    def here(i: dict[str, Any]) -> bool:
        return bool(i["root"] == root and i["rel"] and i["rel"].rpartition("/")[0] == path)

    subs = sorted((f for f in every if here(f)), key=lambda f: f["name"].lower())
    rows = sorted((i for i in inv["items"] if here(i)), key=lambda i: i["name"].lower())
    return {
        "root": root, "label": label, "path": path, "current": public(current),
        "folders": [public(f) for f in subs],
        "items": [public(i) for i in rows[offset : offset + limit]], "total": len(rows),
        "shortcuts": [], "truncated": bool(inv["truncated"]),
    }  # fmt: skip


def agent_descriptor(cfg: StorageSettings, iid: str) -> int | None:
    """A read-only descriptor of a file the API has no view of (the SSD), opened by the agent."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(10)
            c.connect(str(cfg.STORAGE_MANAGER_DIR / "preview.sock"))
            c.sendall(iid.encode())
            _, fds, _, _ = socket.recv_fds(c, 16, 1)
    except OSError:
        return None
    return fds[0] if fds else None


def open_direct(cfg: StorageSettings, path: str) -> int | None:
    """The file below the HDD root, or None. Every path component is opened with O_NOFOLLOW,
    so a link or a swapped folder is refused, not followed."""
    try:
        rel = Path(path).relative_to(cfg.STORAGE_PREVIEW_ROOT)
    except ValueError:
        return None
    if not rel.parts or ".." in rel.parts:
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = -1
    try:
        fd = os.open(cfg.STORAGE_PREVIEW_ROOT, flags | os.O_DIRECTORY)
        for part in rel.parts[:-1]:
            nxt = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return os.open(rel.parts[-1], flags | os.O_NONBLOCK, dir_fd=fd)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def open_preview(cfg: StorageSettings, iid: str) -> tuple[int, os.stat_result, dict[str, Any]]:
    """An open descriptor of an inventoried file: directly, or from the agent (SSD files)."""
    item = find(cfg, iid)
    if item is None:
        raise StorageError(404, "not_found", "no such item")
    unavailable = StorageError(409, "preview_unavailable", "this file cannot be previewed here")
    if not item["preview"]:
        raise unavailable
    out = open_direct(cfg, item["path"])
    if out is None:
        out = agent_descriptor(cfg, iid)
    if out is None:
        raise unavailable
    st = os.fstat(out)
    if not stat.S_ISREG(st.st_mode):
        os.close(out)
        raise unavailable
    return out, st, item


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """(start, end inclusive), None for the whole file. Raises 416 when unsatisfiable."""
    if not header:
        return None
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or not (m[1] or m[2]):
        return None
    if m[1]:
        start, end = int(m[1]), min(int(m[2]) if m[2] else size - 1, size - 1)
    else:
        start, end = max(0, size - int(m[2])), size - 1
    if start > end:
        raise StorageError(416, "bad_range", "range not satisfiable")
    return start, end


def duplicates(cfg: StorageSettings) -> dict[str, Any]:
    d = load(cfg, "duplicates.json") or {}
    by_id = {i["id"]: i for i in inventory(cfg)["items"]}
    groups = []
    for g in d.get("groups", []):
        rows = [public(by_id[i]) for i in g["ids"] if i in by_id]
        if len(rows) > 1:
            groups.append({"sha256": g["sha256"], "bytes": g["bytes"],
                           "wasted_bytes": g["bytes"] * (len(rows) - 1),
                           "items": rows})  # fmt: skip
    return {"groups": groups, "scanned_at": d.get("scanned_at"), "partial": bool(d.get("partial"))}


def trash(cfg: StorageSettings) -> dict[str, Any]:
    d = load(cfg, "trash.json") or {"items": [], "retention_days": 30}
    now = datetime.now(UTC)
    rows = [{**r, "expired": datetime.fromisoformat(r["expires_at"]) <= now} for r in d["items"]]
    return {"items": rows, "total_bytes": sum(r["bytes"] or 0 for r in rows),
            "retention_days": d["retention_days"]}  # fmt: skip


def build_plan(cfg: StorageSettings, action: str, ids: list[str]) -> dict[str, Any]:
    ids = list(dict.fromkeys(ids))
    out: list[dict[str, Any]] = []
    services: set[str] = set()
    warnings: list[str] = []
    estimated, disk = 0, None
    if action in ("restore", "purge"):
        rows = {r["id"]: r for r in trash(cfg)["items"]}
        for i in ids:
            r = rows.get(i)
            out.append({"id": i, "name": r["name"] if r else i,
                        "path": r["original_path"] if r else "",
                        "bytes": r["bytes"] if r else None,
                        "ok": r is not None,
                        "reason": None if r else "Not in the trash"})  # fmt: skip
            if r and action == "purge":
                estimated += r["bytes"] or 0
                disk = r["disk"] if disk in (None, r["disk"]) else disk
        if action == "purge":
            warnings.append("This deletes the files permanently. They cannot be restored.")
            if any(r and not r["expired"] for r in (rows.get(i) for i in ids)):
                warnings.append("Some of these are still within the retention period.")
    else:
        d = inventory(cfg)
        inv = {i["id"]: i for i in [*d["items"], *d.get("folders", [])]}
        for i in ids:
            it = inv.get(i)
            why = None
            if it is None:
                why = "No longer in the library"
            elif it["protected"]:
                why = it["protect_reason"] or "Protected"
            elif action not in it["actions"]:
                why = "This action is not available for it"
            out.append({"id": i, "name": it["name"] if it else i, "path": it["path"] if it else "",
                        "bytes": it["bytes"] if it else None, "ok": why is None,
                        "reason": why})  # fmt: skip
            if it is not None and why is None:
                services.add(it["service"])
                if action != "trash":
                    estimated += it["bytes"] or 0
                    disk = "ssd"
        if action == "trash":
            warnings.append("Space is freed only when the trash is purged.")
            inside = sum(i.get("files") or 0 for i in (inv.get(k) for k in ids) if i)
            if inside:
                warnings.append(f"This includes {inside} files inside the selected folders.")
        elif action == "move":
            warnings.append("The file is copied to the HDD, checked, and replaced by a link.")
        else:
            warnings.append("Removed images cannot be restored. Shared layers can free less space.")
    ok = sum(r["ok"] for r in out)
    if any(r["ok"] and r["bytes"] is None for r in out):
        warnings.append("Some sizes are unknown, so the estimate is too low.")
    return {
        "plan_id": str(uuid.uuid4()), "action": action,
        "expires_at": (datetime.now(UTC) + timedelta(seconds=cfg.STORAGE_PLAN_TTL_SECONDS))
        .isoformat(timespec="seconds"),
        "items": out, "ok_count": ok, "blocked_count": len(out) - ok,
        "estimated_bytes": estimated, "estimated_disk": disk,
        "affected_services": sorted(services), "warnings": warnings,
        "reversible": action in ("trash", "restore", "move"), "needs_password": True,
    }  # fmt: skip


def submit(cfg: StorageSettings, request: dict[str, Any]) -> None:
    """One request file, written completely before the agent can see it."""
    if agent_state(cfg)["state"] != "ok":
        raise StorageError(503, "agent_unavailable", "the storage agent is not running")
    inbox = cfg.STORAGE_MANAGER_DIR / "inbox"
    tmp = inbox / f".{request['id']}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(request, f)
        os.replace(tmp, inbox / f"{request['id']}.json")
    except OSError:
        raise StorageError(503, "agent_unavailable", "the request could not be filed") from None


def queued(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": request["id"], "action": request["action"], "state": "queued",
        "requested_by": request["requested_by"], "created_at": request["created_at"],
        "finished_at": None, "estimated_bytes": request["estimated_bytes"], "actual_bytes": None,
        "items": [{**i, "state": "queued", "message": None} for i in request["items"]],
    }  # fmt: skip


def operation(cfg: StorageSettings, oid: uuid.UUID) -> dict[str, Any] | None:
    base = cfg.STORAGE_MANAGER_DIR
    for path, fresh in (
        (base / "state/operations" / f"{oid}.json", False),
        (base / "inbox" / f"{oid}.json", True),
        (base / "state/operations" / f"{oid}.json", False),  # picked up between the two reads
    ):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        return queued(data) if fresh else data
    return None


def operations(cfg: StorageSettings, limit: int) -> list[dict[str, Any]]:
    out = []
    for d in ("inbox", "state/operations"):
        for p in (cfg.STORAGE_MANAGER_DIR / d).glob("*.json"):
            try:
                op = operation(cfg, uuid.UUID(p.stem))
            except ValueError:
                continue
            if op and op["action"] != "config":
                out.append(op)
    out = list({o["id"]: o for o in out}.values())
    out.sort(key=lambda o: str(o["created_at"]), reverse=True)
    return out[:limit]
