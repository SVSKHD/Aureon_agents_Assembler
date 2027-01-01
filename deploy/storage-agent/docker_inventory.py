#!/usr/bin/env python3
"""Docker storage statistics for the Storage Manager: the only part that talks to Docker.

It takes no requests, runs one fixed read-only query (`GET /system/df`), and publishes a short
list of named fields. Environment variables, commands, labels, mounts and network details are
never copied. It can write to one folder only and cannot start programs. The file agent reads the
result as data and has no access to Docker itself.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # "python3 -I" leaves it out
import sandbox

QUERY = "/v1.52/system/df"
SOCKET = "/run/docker.sock"
NAME = re.compile(r"[^\w./:@+-]")


class Docker(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(300)
        self.sock.connect(SOCKET)


def text(value: Any, limit: int = 200) -> str:
    return NAME.sub("_", str(value or ""))[:limit]


def number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def summarize(df: dict[str, Any]) -> dict[str, Any]:
    """Only the fields named here leave this program."""
    containers = df.get("Containers") or []
    used = {str(c.get("ImageID")) for c in containers}
    images = [
        {
            "id": text(i.get("Id")), "bytes": number(i.get("Size")),
            "tags": [text(t) for t in (i.get("RepoTags") or [])][:20],
            "in_use": str(i.get("Id")) in used, "created": number(i.get("Created")),
        }
        for i in df.get("Images") or []
    ]  # fmt: skip
    rows = [
        {
            "id": text(c.get("Id")), "name": text((c.get("Names") or ["?"])[0]).lstrip("/"),
            "state": text(c.get("State"), 20), "bytes": number(c.get("SizeRw")),
        }
        for c in containers
    ]  # fmt: skip
    volumes = []
    for v in df.get("Volumes") or []:
        usage = v.get("UsageData") or {}
        volumes.append({
            "name": text(v.get("Name")), "bytes": number(usage.get("Size")),
            "in_use": (number(usage.get("RefCount")) or 0) > 0,
        })  # fmt: skip

    def total(key: str) -> int | None:
        return number((df.get(key) or {}).get("TotalSize"))

    return {
        "images": images, "containers": rows, "volumes": volumes,
        "totals": {
            "images_bytes": total("ImageUsage"), "build_cache_bytes": total("BuildCacheUsage"),
            "volumes_bytes": total("VolumeUsage"), "containers_bytes": total("ContainerUsage"),
        },
    }  # fmt: skip


def smart(drives: dict[str, str]) -> dict[str, str | None]:
    """Disk health from UDisks: one fixed property per drive named in the config."""
    out: dict[str, str | None] = {}
    for disk, drive in drives.items():
        try:
            r = subprocess.run(  # noqa: S603
                ["/usr/bin/busctl", "get-property", "org.freedesktop.UDisks2",
                 f"/org/freedesktop/UDisks2/drives/{drive}",
                 "org.freedesktop.UDisks2.Drive.Ata", "SmartFailing"],
                capture_output=True, text=True, timeout=10, check=False,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            out[disk] = None
            continue
        out[disk] = {"b false": "ok", "b true": "failing"}.get(r.stdout.strip())
    return out


def main() -> None:
    cfg = json.loads(Path(__file__).with_name("config.json").read_text())
    if not os.path.isfile(cfg["hdd_marker"]):
        raise SystemExit("the HDD is not mounted")
    out = Path(cfg["inventory_dir"])  # the file agent can only read it
    out.mkdir(exist_ok=True)
    health = smart(cfg.get("drives", {}))
    sandbox.files({"/usr": sandbox.RO, str(out): sandbox.RW})
    c = Docker("docker")
    c.request("GET", QUERY)
    r = c.getresponse()
    if r.status != 200:
        raise SystemExit(f"Docker answered {r.status}")
    data = summarize(json.loads(r.read()))
    data.update(smart=health, generated_at=datetime.now(UTC).isoformat(timespec="seconds"))
    tmp = out / ".inventory.tmp"
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.replace(tmp, out / "inventory.json")
    print(f"{len(data['images'])} images, {len(data['volumes'])} volumes", file=sys.stderr)


if __name__ == "__main__":
    main()
