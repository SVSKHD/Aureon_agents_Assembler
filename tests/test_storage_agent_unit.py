"""The storage host agent (deploy/storage-agent) on real files in a temporary folder."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

AGENT_DIR = Path(__file__).parents[1] / "deploy/storage-agent"


def load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, AGENT_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sa = load("storage_agent")
sandbox = load("sandbox")
inventory = load("docker_inventory")


def put(path: Path, data: bytes = b"x" * 2000, days: float = 30) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    t = time.time() - days * 86400
    os.utime(path, (t, t))
    return path


@pytest.fixture
def env(tmp_path: Path) -> Any:
    ssd, hdd = tmp_path / "ssd", tmp_path / "hdd"
    for d in (ssd / "reel/src", ssd / "cache", hdd / "db", ssd / "links"):
        d.mkdir(parents=True)
    (hdd / ".mounted").touch()
    cfg = {
        "state_dir": str(hdd / "sm"), "disks": {"ssd": str(ssd), "hdd": str(hdd)},
        "hdd_marker": str(hdd / ".mounted"), "hdd_keep_gb": 0, "copy_mb_per_s": 1000,
        "require_two_disks": False, "inventory_dir": str(hdd / "inventory"),
        "request_uids": [os.getuid()],
        "trash_dirs": {"ssd": str(ssd / "trash"), "hdd": str(hdd / "sm/trash")},
        "link_dirs": [str(ssd / "links")],
        "roots": [
            {"id": "reel", "path": str(ssd / "reel"), "service": "Reels", "disk": "ssd",
             "policy": "manage", "project": True, "min_bytes": 1},
            {"id": "cache", "path": str(ssd / "cache"), "service": "Tools", "disk": "ssd",
             "policy": "manage", "listing": "children", "category": "temp"},
            {"id": "db", "path": str(hdd / "db"), "service": "DB", "disk": "hdd",
             "policy": "protected", "reason": "Database", "min_bytes": 1},
        ],
    }  # fmt: skip
    return sa.Agent(cfg), ssd, hdd


def ask(a: Any, action: str, *ids: str, **extra: Any) -> dict[str, Any]:
    rid = str(uuid.uuid4())
    req = {"id": rid, "action": action, "requested_by": "me", "created_at": "2026-01-01T00:00:00Z",
           "items": [{"id": i, "name": "n", "path": "p"} for i in ids], **extra}  # fmt: skip
    (a.inbox / f"{rid}.json").write_text(json.dumps(req))
    a.poll()
    out: dict[str, Any] = sa.read_json(a.ops / f"{rid}.json", {})
    return out


def by_name(a: Any) -> dict[str, dict[str, Any]]:
    return {i["name"]: i for i in a.items.values()}


def test_protection_rules(env: Any) -> None:
    a, ssd, hdd = env
    r = ssd / "reel"
    put(r / "out/old.mp4")
    put(r / "out/new.mp4", days=0)
    put(r / "out/used.mp4")
    put(r / "src/plate.png")
    put(r / "src/film.py", b"open('out/used.mp4')")
    put(r / "out/.env")
    put(r / "out/my-credentials.json")
    put(r / "node_modules/x.png")
    linked = put(r / "out/linked.mp4")
    (ssd / "links/l").symlink_to(linked)
    os.link(put(r / "out/hard.mp4"), r / "out/hard2.mp4")
    put(hdd / "db/base.bin")
    a.setup()
    a.scan()
    got = {n: i["protect_reason"] for n, i in by_name(a).items()}
    assert got.pop("old.mp4") is None
    assert "Changed" in got["new.mp4"] and "Referenced" in got["used.mp4"]
    assert "asset" in got["plate.png"] and got["base.bin"] == "Database"
    assert "links to this" in got["linked.mp4"] and "hard link" in got["hard.mp4"]
    assert not {".env", "my-credentials.json", "x.png"} & set(got)


def test_open_file_is_protected(env: Any) -> None:
    a, ssd, _ = env
    p = put(ssd / "reel/out/a.mp4")
    a.setup()
    with open(p, "rb"):
        a.scan()
        assert "Open" in by_name(a)["a.mp4"]["protect_reason"]


def test_trash_restore_purge(env: Any) -> None:
    a, ssd, _ = env
    p = put(ssd / "reel/out/a.mp4", b"hello" * 1000)
    a.setup()
    a.scan()
    op = ask(a, "trash", by_name(a)["a.mp4"]["id"])
    assert op["state"] == "done" and op["actual_bytes"] == 0 and not p.exists()
    t = sa.read_json(a.state / "trash.json")["items"][0]
    assert t["original_path"] == str(p) and not t["expired"]
    assert ask(a, "restore", t["id"])["state"] == "done"
    assert p.read_bytes() == b"hello" * 1000
    a.scan()
    ask(a, "trash", by_name(a)["a.mp4"]["id"])
    put(p, b"other")  # the place is taken: restore must not overwrite it
    tid = sa.read_json(a.state / "trash.json")["items"][0]["id"]
    assert ask(a, "restore", tid)["items"][0]["state"] == "skipped" and p.read_bytes() == b"other"
    done = ask(a, "purge", tid)
    assert done["state"] == "done" and done["actual_bytes"] > 0
    assert sa.read_json(a.state / "trash.json")["items"] == []
    assert len((a.state / "audit.jsonl").read_text().splitlines()) == 5


def test_expired_trash_is_never_purged_by_itself(env: Any) -> None:
    a, ssd, _ = env
    put(ssd / "reel/out/a.mp4")
    a.setup()
    a.scan()
    ask(a, "trash", by_name(a)["a.mp4"]["id"])
    rec = next((ssd / "trash").glob("*.json"))
    rec.write_text(rec.read_text().replace(sa.read_json(rec)["deleted_at"], "2020-01-01T00:00:00Z"))
    a.refresh()
    a.poll()
    items = sa.read_json(a.state / "trash.json")["items"]
    assert len(items) == 1 and items[0]["expired"] and list((ssd / "trash").glob("*.data"))


def test_move_verifies_and_links(env: Any) -> None:
    a, ssd, hdd = env
    p = put(ssd / "reel/out/a.mp4", os.urandom(300_000))
    data = p.read_bytes()
    a.setup()
    a.scan()
    op = ask(a, "move", by_name(a)["a.mp4"]["id"])
    assert op["state"] == "done" and op["actual_bytes"] >= 300_000
    assert p.is_symlink() and p.read_bytes() == data
    assert os.path.realpath(p).startswith(str(hdd / "sm/moved/reel"))
    assert not list((hdd / "sm/moved").rglob("*.part"))


def test_nothing_protected_or_changed_is_touched(env: Any) -> None:
    a, ssd, hdd = env
    p, db = put(ssd / "reel/out/a.mp4"), put(hdd / "db/base.bin")
    a.setup()
    a.scan()
    ids = by_name(a)
    put(p, b"new content", days=29)
    op = ask(a, "trash", ids["a.mp4"]["id"], ids["base.bin"]["id"], "0" * 24)
    assert op["state"] == "failed" and {i["state"] for i in op["items"]} == {"skipped"}
    assert p.exists() and db.exists()


def test_symlink_swap_and_traversal_are_refused(env: Any, tmp_path: Path) -> None:
    a, ssd, _ = env
    victim = put(tmp_path / "outside/a.mp4")
    put(ssd / "reel/out/a.mp4")
    a.setup()
    a.scan()
    it = by_name(a)["a.mp4"]
    (ssd / "reel/out").rename(ssd / "gone")
    (ssd / "reel/out").symlink_to(victim.parent)  # the folder becomes a link after the scan
    assert ask(a, "trash", it["id"])["items"][0]["state"] == "skipped" and victim.exists()
    for rel in ("../../outside/a.mp4", "/etc/passwd", "a/../b", "", "a//b", "."):
        with pytest.raises(sa.Refused), sa.parent_fd(str(ssd / "reel"), rel):
            pass


def test_folder_with_recent_file_inside_is_protected(env: Any) -> None:
    a, ssd, _ = env
    put(ssd / "cache/pip/deep/x", days=0)
    put(ssd / "cache/old/deep/x")
    for d in (ssd / "cache/pip/deep", ssd / "cache/pip", ssd / "cache/old/deep", ssd / "cache/old"):
        os.utime(d, (1, 1))
    a.setup()
    a.scan()
    n = by_name(a)
    assert n["pip"]["protected"] and not n["old"]["protected"]
    assert ask(a, "trash", n["old"]["id"])["state"] == "done"


def test_bad_requests(env: Any) -> None:
    a, _, _ = env
    a.setup()
    a.scan()
    assert ask(a, "rm -rf") == {}
    a.cfg["request_uids"] = [os.getuid() + 1]
    assert ask(a, "trash", "0" * 24) == {}
    assert not list(a.inbox.glob("*.json"))


def test_refuses_without_hdd(env: Any) -> None:
    a, _, hdd = env
    (hdd / ".mounted").unlink()
    with pytest.raises(SystemExit):
        a.setup()
    (hdd / ".mounted").touch()
    a.cfg["require_two_disks"] = True  # both folders are on one disk here
    with pytest.raises(SystemExit):
        a.setup()


def test_interrupted_operation_is_not_repeated(env: Any) -> None:
    a, _, _ = env
    a.setup()
    oid = str(uuid.uuid4())
    op = {"id": oid, "state": "running", "items": [{"state": "queued"}, {"state": "done"}]}
    sa.write_json(a.ops / f"{oid}.json", op)
    a.setup()
    assert [i["state"] for i in sa.read_json(a.ops / f"{oid}.json")["items"]] == ["skipped", "done"]


def test_docker_is_shown_from_the_inventory_and_never_changed(env: Any) -> None:
    a, _, hdd = env
    a.setup()
    used, free, held = ("sha256:" + c * 64 for c in "acb")
    df = {
        "Images": [
            {"Id": used, "RepoTags": ["app:dev"], "Size": 5, "Labels": {"k": "s3cret"}},
            {"Id": free, "RepoTags": [], "Size": 7},
            {"Id": held, "RepoTags": ["app:rollback"], "Size": 9},
        ],
        "Containers": [
            {"Id": "c1", "Names": ["/app"], "ImageID": used, "State": "running", "SizeRw": 3,
             "Command": "run --password s3cret", "Labels": {"token": "s3cret"},
             "Env": ["KEY=s3cret"], "Mounts": [{"Source": "/s3cret"}],
             "NetworkSettings": {"x": "s3cret"}},
        ],
        "Volumes": [{"Name": "v" * 64, "UsageData": {"Size": 11, "RefCount": 0},
                     "Options": {"o": "password=s3cret"}, "Mountpoint": "/s3cret"}],
        "ImageUsage": {"TotalSize": 21},
    }  # fmt: skip
    out = inventory.summarize(df)
    assert "s3cret" not in json.dumps(out)
    assert set(out["containers"][0]) == {"id", "name", "state", "bytes"}
    assert set(out["images"][0]) == {"id", "bytes", "tags", "in_use", "created"}
    assert set(out["volumes"][0]) == {"name", "bytes", "in_use"}
    a.scan_docker()
    assert a.docker_items == []  # no inventory yet
    (hdd / "inventory").mkdir()
    (hdd / "inventory/inventory.json").write_text(json.dumps({**out, "smart": {"ssd": "ok"}}))
    a.scan_docker()
    assert len(a.docker_items) == 5 and a.docker_sum["images_bytes"] == 21
    assert all(i["protected"] and i["actions"] == [] for i in a.docker_items)
    assert "remove_image" not in sa.ACTIONS
    for action in ("trash", "purge"):
        op = ask(a, action, *[i["id"] for i in a.docker_items])
        assert not [i for i in op["items"] if i["state"] == "done"]


def test_the_file_agent_has_no_way_to_docker_or_programs() -> None:
    src = (AGENT_DIR / "storage_agent.py").read_text()
    for word in ("subprocess", "docker.sock", "os.system", "os.exec", "os.posix_spawn", "Popen"):
        assert word not in src, word
    helper = (AGENT_DIR / "docker_inventory.py").read_text()
    assert helper.count(".request(") == 1 and 'c.request("GET", QUERY)' in helper
    assert "sys.argv" not in helper and "input(" not in helper and "environ" not in helper


@pytest.mark.skipif(not sandbox.supported(), reason="needs Landlock and seccomp on x86-64")
def test_kernel_limits_hold(tmp_path: Path) -> None:
    ok, closed = tmp_path / "ok", tmp_path / "closed"
    ok.mkdir()
    closed.mkdir()
    (closed / "f").write_text("x")
    code = f"""
import errno, os, socket, subprocess, sys, threading
sys.path.insert(0, {str(AGENT_DIR)!r})
import sandbox
srv = socket.socket(socket.AF_UNIX); srv.bind({str(tmp_path / "s")!r}); srv.listen()
sandbox.files({{"/usr": sandbox.RO, {str(ok)!r}: sandbox.RW}})
sandbox.no_new_connections()
def denied(f):
    try: f()
    except OSError as e: assert e.errno in (errno.EPERM, errno.EACCES), e
    else: raise SystemExit("not denied")
def shell(): subprocess.run(["/usr/bin/true"])
denied(lambda: socket.socket(socket.AF_UNIX)); denied(lambda: socket.socket(socket.AF_INET))
denied(lambda: srv.connect("/run/docker.sock")); denied(socket.socketpair)
denied(lambda: os.execv("/usr/bin/true", ["true"])); denied(shell)
denied(lambda: os.kill(os.getppid(), 0)); denied(lambda: open("/etc/passwd"))
denied(lambda: os.chmod({str(closed / "f")!r}, 0)); denied(lambda: os.unlink({str(closed / "f")!r}))
denied(lambda: os.rename({str(closed / "f")!r}, {str(ok / "f")!r}))
if os.fork() == 0:
    denied(lambda: socket.socket(socket.AF_UNIX)); os._exit(0)
assert os.wait()[1] == 0
open({str(ok / "a")!r}, "w").close(); os.rename({str(ok / "a")!r}, {str(ok / "b")!r})
t = threading.Thread(target=lambda: print("fine")); t.start(); t.join()
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert (r.returncode, r.stdout) == (0, "fine\n"), r.stderr
    assert (closed / "f").exists() and (ok / "b").exists()


def test_real_config_writes_only_where_nothing_runs() -> None:
    cfg = json.loads((AGENT_DIR / "config.json").read_text())
    managed = {r["id"] for r in cfg["roots"] if r["policy"] == "manage"}
    assert not managed & {"caches", "scratch", "aquakart-live", "aquakart-template",
                          "aquakart-hdd", "motiondozze", "backups", "kratos"}  # fmt: skip


def test_overview_is_published_before_and_during_long_scans(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _, _ = env
    a.setup()
    seen = []
    monkeypatch.setattr(a, "scan", lambda: seen.append((a.state / "overview.json").exists()))
    a.refresh()
    assert seen == [True]
    (a.state / "overview.json").unlink()
    a.beat_at = -1e9
    a.pace(time.monotonic(), 1, 1e9)
    assert (a.state / "overview.json").exists()


def folder(a: Any, rel: str) -> dict[str, Any]:
    out: dict[str, Any] = next(f for f in a.folders.values() if f["rel"] == rel)
    return out


def age(path: Path, days: float = 30) -> None:
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_folder_is_trashed_and_restored_whole(env: Any) -> None:
    a, ssd, _ = env
    d = ssd / "reel/out"
    put(d / "one.mp4", b"1" * 3000)
    put(d / "deep/two.mp4", b"2" * 3000)
    age(d / "deep")
    age(d)
    a.setup()
    a.scan()
    f = folder(a, "out")
    assert (f["files"], f["bytes"], f["protected"]) == (2, 6000, False)
    assert ask(a, "trash", f["id"])["state"] == "done" and not d.exists()
    listed = sa.read_json(a.state / "inventory.json")
    assert not [i for i in listed["items"] if i["rel"].startswith("out/")]
    assert not [i for i in listed["folders"] if i["rel"].startswith("out")]
    t = sa.read_json(a.state / "trash.json")["items"][0]
    assert ask(a, "restore", t["id"])["state"] == "done"
    assert (d / "deep/two.mp4").read_bytes() == b"2" * 3000
    assert {"one.mp4", "two.mp4"} <= set(by_name(a))


@pytest.mark.parametrize("name", [".env", "node_modules/x.js", "used.mp4", "link", "new.mp4"])
def test_folder_is_protected_by_anything_inside(env: Any, name: str) -> None:
    a, ssd, _ = env
    d = ssd / "reel/out"
    put(d / "one.mp4")
    put(ssd / "reel/src/film.py", b"open('used.mp4')")
    if name == "link":
        (d / "link").symlink_to(ssd)
    else:
        put(d / name, days=0 if name == "new.mp4" else 30)
    age(d)
    a.setup()
    a.scan()
    f = folder(a, "out")
    assert f["protected"] and f["actions"] == []
    assert ask(a, "trash", f["id"])["items"][0]["state"] == "skipped" and d.exists()


def test_folder_that_gained_a_file_after_the_scan_is_kept(env: Any) -> None:
    a, ssd, _ = env
    d = ssd / "reel/out"
    put(d / "deep/one.mp4")
    age(d / "deep")
    age(d)
    a.setup()
    a.scan()
    put(d / "deep/new.mp4", days=0)
    assert ask(a, "trash", folder(a, "out")["id"])["items"][0]["state"] == "skipped"
    assert d.exists()


def test_library_top_and_protected_roots_cannot_be_trashed(env: Any) -> None:
    a, _, hdd = env
    put(hdd / "db/x/base.bin")
    age(hdd / "db/x")
    a.setup()
    a.scan()
    assert all(f["protected"] for f in a.folders.values() if f["rel"] in ("", "x"))


def test_moves_wait_for_a_reel(env: Any, tmp_path: Path) -> None:
    a, ssd, _ = env
    p = put(ssd / "reel/out/a.mp4")
    lock = tmp_path / "produce.lock"
    lock.touch()
    a.cfg["busy_locks"] = [str(lock)]
    a.setup()
    a.scan()
    with open(lock) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert a.busy()
        op = ask(a, "move", by_name(a)["a.mp4"]["id"])
        assert "reel" in op["items"][0]["message"] and not p.is_symlink()
    assert not a.busy()
    assert ask(a, "move", by_name(a)["a.mp4"]["id"])["state"] == "done" and p.is_symlink()


def test_a_second_agent_does_not_start(env: Any) -> None:
    a, _, _ = env
    a.setup()
    with pytest.raises(SystemExit, match="already running"):
        sa.Agent(a.cfg).setup()


def test_an_earlier_root_singles_out_one_project(env: Any) -> None:
    a, ssd, _ = env
    put(ssd / "work/p-live/a.mp4")
    put(ssd / "work/p-old/b.mp4")
    base = {"service": "Reels", "disk": "ssd", "min_bytes": 1}
    a.cfg["roots"] = [
        {**base, "id": "live", "path": str(ssd / "work/p-live"), "policy": "protected",
         "reason": "In daily use"},
        {**base, "id": "p", "path": str(ssd / "work/p-*"), "policy": "manage"},
    ]  # fmt: skip
    a.setup()
    a.scan()
    got = {n: i["protect_reason"] for n, i in by_name(a).items()}
    assert got == {"a.mp4": "In daily use", "b.mp4": None} and len(a.items) == 2
