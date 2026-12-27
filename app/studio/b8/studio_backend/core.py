"""Isolated Studio development backend. Production adapters are explicitly gated."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Literal

from fastapi import HTTPException
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field

IDENT = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$"
FOLDER = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"
BRANDS = {"motiondozze": "MotionDozze", "sevenhills": "SevenHills Tirupati", "svskhd": "SVSKHD"}
BASE = Path(__file__).resolve().parents[1]
V3 = Draft202012Validator(json.loads((BASE / "contracts/project.schema.json").read_text()))
MAX_JSON = 12 * 1024 * 1024
MEDIA_TYPES = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".mp3": "audio/mpeg", ".wav": "audio/wav",
    ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".aac": "audio/aac",
}
def now() -> str:
    return datetime.now(timezone.utc).isoformat()
def fail(status: int, code: str, message: str):
    raise HTTPException(status, detail={"code": code, "message": message})
def stable(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
def hash_obj(obj) -> str:
    return hashlib.sha256(stable(obj).encode()).hexdigest()
def file_hash(p: Path) -> str:
    st = p.stat()
    h = hashlib.sha256()
    with p.open("rb") as f:
        for data in iter(lambda: f.read(1024 * 1024), b""):
            h.update(data)
    post = p.stat()
    if (st.st_size, st.st_mtime_ns, st.st_ino) != (post.st_size, post.st_mtime_ns, post.st_ino):
        fail(409, "asset_changed", "Asset changed while being hashed; retry after generation finishes.")
    return h.hexdigest()
def read_json(p: Path):
    if p.stat().st_size > MAX_JSON:
        fail(413, "manifest_too_large", "JSON exceeds the size limit.")
    try:
        return json.loads(p.read_text(), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    except (ValueError, OSError):
        fail(422, "invalid_json", "File must contain valid finite JSON.")
def path_at(root: Path, relative: str, *, directory=False) -> Path:
    """Only relative POSIX paths under a trusted directory, without symlink components."""
    parts = relative.split("/")
    if not relative or relative.startswith("/") or "\\" in relative or "\x00" in relative or any(x in ("", ".", "..") for x in parts):
        fail(422, "invalid_path", "Relative paths without traversal are required.")
    if PurePosixPath(relative).is_absolute():
        fail(422, "invalid_path", "Absolute paths are not allowed.")
    p = root
    for part in parts:
        p = p / part
        if p.is_symlink():
            fail(422, "invalid_path", "Symlinks are not accepted.")
    try:
        p.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (ValueError, OSError, RuntimeError):
        fail(404, "file_not_found", "Path not found within project storage.")
    if not (p.is_dir() if directory else p.is_file()):
        fail(404, "file_not_found", "Requested file or folder is missing.")
    return p

@dataclass(frozen=True)
class Settings:
    media_root: Path
    db_path: Path
    token: str
    brands: frozenset[str] = frozenset(BRANDS)
    app_origin: str | None = None

    def __post_init__(self):
        # Excluded workspaces remain untouched in existing databases, never claimed by Studio workers.
        object.__setattr__(self,"brands",frozenset(self.brands)&frozenset(BRANDS))
        if not self.brands:raise ValueError("No enabled Studio workspaces.")

    @classmethod
    def from_env(cls):
        root = Path(os.environ.get("STUDIO_MEDIA_ROOT", str(BASE / ".local/media"))).expanduser()
        db = Path(os.environ.get("STUDIO_DB_PATH", str(BASE / ".local/studio.sqlite3"))).expanduser()
        token = os.environ.get("STUDIO_DEV_TOKEN", "")
        if len(token) < 24:
            raise RuntimeError("Set STUDIO_DEV_TOKEN to a random secret of at least 24 characters.")
        if os.environ.get("STUDIO_ENV", "development") != "development":
            raise RuntimeError("Production Spasta auth and PostgreSQL adapters are pending; dev server cannot be used in production.")
        return cls(root, db, token, frozenset(os.environ.get("STUDIO_BRANDS", ",".join(BRANDS)).split(",")), os.environ.get("STUDIO_APP_ORIGIN"))

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

class AssetInput(Strict):
    id: str = Field(pattern=IDENT)
    path: str = Field(min_length=1, max_length=500)
    role: Literal["original_video", "cover", "caption", "scene", "image", "narration", "music", "sound_effect", "model", "source", "other"]
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    license: str = Field(default="", max_length=500)
    attribution: str = Field(default="", max_length=500)

class Manifest(Strict):
    version: Literal[1]
    brand_id: str = Field(pattern=FOLDER)
    project_id: str = Field(pattern=IDENT)
    title: str = Field(min_length=1, max_length=200)
    assets: list[AssetInput] = Field(min_length=1, max_length=1000)
    native_project: str | None = Field(default=None, max_length=500)
    caption: str = Field(default="", max_length=10000)

class ImportRequest(Strict):
    folder: str = Field(pattern=FOLDER)

class RevisionRequest(Strict):
    base_revision: int = Field(ge=1)
    caption: str | None = Field(default=None, max_length=10000)
    timeline: dict | None = None
    cover_asset_id: str | None = Field(default=None, pattern=IDENT)

class ApproveRequest(Strict):
    revision: int = Field(ge=1)
    render_job_id: str | None = Field(default=None, pattern=IDENT)

class CreativeRequest(Strict):
    topic: str = Field(min_length=1, max_length=5000)
    duration_seconds: int = Field(default=30, ge=5, le=180)
    engine: Literal["claude-cli", "claude-gpt"] = "claude-cli"
    outputs: list[Literal["video", "cover", "caption", "native_project", "audio", "scenes"]] = Field(default_factory=lambda: ["video", "cover", "caption", "native_project", "audio", "scenes"], min_length=1, max_length=6)
    idempotency_key: str = Field(min_length=8, max_length=120)

def validate_timeline(data: dict, brand: str, pid: str, asset_ids: set[str]) -> str:
    """Exact archived v3 shape; v4 structural checks, not full frontend runtime parity."""
    if not isinstance(data, dict) or data.get("schema") not in (3, 4):
        fail(422, "unsupported_schema", "Only schema 3 and 4 are supported at import.")
    if len(stable(data).encode()) > MAX_JSON:
        fail(413, "timeline_too_large", "Timeline exceeds size limit.")
    if data.get("brandId") != brand or data.get("id") != pid:
        fail(422, "identity_mismatch", "Native timeline brand/project identity must match manifest.")
    if data["schema"] == 3:
        err = next(V3.iter_errors(data), None)
        if err:
            fail(422, "invalid_timeline", "Legacy project schema validation failed.")
    required = {"schema","id","brandId","name","kind","revision","fps","width","height","aspect","brief","caption","scenes","tracks","clips","renderDependencies","licensing","versions","rendered","updatedAt"}
    if not required.issubset(data):
        fail(422, "invalid_timeline", "Timeline is missing required fields.")
    for field, lo, hi in (("fps",1,120),("width",16,8192),("height",16,8192),("revision",0,1000000)):
        val = data[field]
        if type(val) not in (int,float) or not lo <= val <= hi:
            fail(422, "invalid_timeline", f"Timeline field {field} is invalid.")
        if field != "fps" and type(val) != int:
            fail(422, "invalid_timeline", f"{field} must be an integer.")
    maps = {}
    for field, cap, minimum in (("scenes",500,1),("tracks",100,1),("clips",10000,0)):
        rows = data[field]
        if not isinstance(rows,list) or not minimum <= len(rows) <= cap:
            fail(422, "invalid_timeline", f"Invalid {field} list.")
        ids = [x.get("id") if isinstance(x,dict) else None for x in rows]
        if any(not isinstance(v,str) or not re.fullmatch(IDENT,v) for v in ids) or len(ids)!=len(set(ids)):
            fail(422, "invalid_timeline", f"Invalid or duplicate {field} ID.")
        maps[field] = {k:v for k,v in zip(ids,rows)}
    for s in maps["scenes"].values():
        if type(s.get("duration")) != int or not 1 <= s["duration"] <= 1000000:
            fail(422,"invalid_timeline","Invalid scene duration.")
    for c in maps["clips"].values():
        if c.get("sceneId") is not None and c["sceneId"] not in maps["scenes"]:
            fail(422,"invalid_timeline","Missing scene reference.")
        if c.get("trackId") not in maps["tracks"]:
            fail(422,"invalid_timeline","Missing track reference.")
        if c.get("track") != maps["tracks"][c["trackId"]].get("type"):
            fail(422,"invalid_timeline","Clip track type mismatch.")
        if type(c.get("start")) != int or c["start"] < 0 or type(c.get("duration")) != int or c["duration"] < 1:
            fail(422,"invalid_timeline","Invalid clip range.")
        if c.get("assetId") and c["assetId"] not in asset_ids:
            fail(422,"missing_asset","Timeline refers to an asset not in its manifest.")
        scene3d = c.get("scene3d") or {}
        if isinstance(scene3d,dict):
            refs = []
            for ob in scene3d.get("objects",[]):
                if not isinstance(ob,dict):
                    fail(422,"invalid_timeline","Invalid 3D object.")
                refs += [ob.get("assetId"),(ob.get("material") or {}).get("mapAssetId"),(ob.get("material") or {}).get("normalAssetId")]
            refs.append((scene3d.get("environment") or {}).get("assetId"))
            if any(ref and ref not in asset_ids for ref in refs):
                fail(422,"missing_asset","A 3D layer refers to an unregistered asset.")
        seen = {c["id"]}
        parent = c.get("parentId")
        while parent:
            if parent not in maps["clips"] or parent in seen:
                fail(422,"invalid_timeline","Missing or circular parent layer.")
            seen.add(parent)
            parent = maps["clips"][parent].get("parentId")
    return "legacy_v3_schema" if data["schema"] == 3 else "v4_structural_only"

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
 brand TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, folder TEXT NOT NULL,
 imported_hash TEXT NOT NULL, current_revision INTEGER NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(brand,id), UNIQUE(brand,folder));
CREATE TABLE IF NOT EXISTS assets(
 brand TEXT NOT NULL, project_id TEXT NOT NULL, id TEXT NOT NULL, path TEXT NOT NULL,
 role TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL,
 license TEXT NOT NULL, attribution TEXT NOT NULL,
 PRIMARY KEY(brand,project_id,id),
 FOREIGN KEY(brand,project_id) REFERENCES projects(brand,id));
CREATE TABLE IF NOT EXISTS revisions(
 brand TEXT NOT NULL, project_id TEXT NOT NULL, number INTEGER NOT NULL,
 doc TEXT NOT NULL, content_hash TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(brand,project_id,number),
 FOREIGN KEY(brand,project_id) REFERENCES projects(brand,id));
CREATE TABLE IF NOT EXISTS approvals(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, project_id TEXT NOT NULL, revision INTEGER NOT NULL,
 content_hash TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(brand,project_id,revision,content_hash),
 FOREIGN KEY(brand,project_id,revision) REFERENCES revisions(brand,project_id,number));
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
 request_json TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL,
 UNIQUE(brand,idempotency_key));
CREATE TABLE IF NOT EXISTS job_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, event TEXT NOT NULL,
 payload TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(job_id) REFERENCES jobs(id));
"""
class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.media_root.mkdir(parents=True, exist_ok=True)
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        newly_created = not settings.db_path.exists()
        with self.tx() as db:
            db.executescript(SCHEMA)
        if newly_created:
            settings.db_path.chmod(0o600)
    @contextmanager
    def tx(self, write=False):
        db = sqlite3.connect(self.settings.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
    def project(self, db, brand, pid):
        p=db.execute("SELECT * FROM projects WHERE brand=? AND id=?",(brand,pid)).fetchone()
        if not p: fail(404,"project_not_found","Project does not exist in this brand.")
        return p
    def require_active(self,db,brand,pid):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retention_projects'").fetchone():
            r=db.execute("SELECT state FROM retention_projects WHERE brand=? AND project_id=?",(brand,pid)).fetchone()
            if r and r["state"]!="active":fail(409,"project_archived","Archived project is read-only; operator recovery or reimport required.")
    def retention_state(self,db,brand,pid):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retention_projects'").fetchone():
            r=db.execute("SELECT state FROM retention_projects WHERE brand=? AND project_id=?",(brand,pid)).fetchone()
            if r:return r["state"]
        return "active"
    def revision(self,db,brand,pid,n):
        r=db.execute("SELECT * FROM revisions WHERE brand=? AND project_id=? AND number=?",(brand,pid,n)).fetchone()
        if not r: fail(404,"revision_not_found","Revision was not found.")
        return r
    def assets(self,db,brand,pid):
        return [dict(r) for r in db.execute("SELECT * FROM assets WHERE brand=? AND project_id=? ORDER BY id",(brand,pid))]
    def asset_path(self, p, a):
        root=path_at(self.settings.media_root,p["brand"]+"/"+p["folder"],directory=True)
        return path_at(root,a["path"])
    def verify_asset(self,p,a):
        path=self.asset_path(p,a)
        if path.stat().st_size!=a["bytes"] or file_hash(path)!=a["sha256"]:
            fail(409,"asset_changed","A registered asset changed. Import a new project or register a new version.")
        return path
    def public_project(self,db,p):
        rev=self.revision(db,p["brand"],p["id"],p["current_revision"])
        doc=json.loads(rev["doc"])
        prefix=f"/api/v1/studio/brands/{p['brand']}/projects/{p['id']}"
        assets=[]
        state=self.retention_state(db,p["brand"],p["id"])
        for a in self.assets(db,p["brand"],p["id"]):
            assets.append({k:a[k] for k in ("id","role","sha256","bytes","license","attribution")} | {"name":Path(a["path"]).name,"url":f"{prefix}/assets/{a['id']}"})
            if state!="active" and a["role"]=="original_video":assets[-1].update({"availability":"archived","url":None})
        publication={"published":False,"destinations":[]}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='publication_targets'").fetchone():
            targets=db.execute("""SELECT t.id,t.platform,t.status,t.post_id,t.post_url,t.verified_at,b.revision
                FROM publication_targets t JOIN publication_batches b ON b.id=t.batch_id
                WHERE t.brand=? AND b.project_id=? ORDER BY t.at""",(p["brand"],p["id"])).fetchall()
            current=[t for t in targets if t["revision"]==p["current_revision"] and t["status"]!="cancelled"]
            publication={"published":bool(current) and all(t["status"]=="published" and t["verified_at"] for t in current),
                "destinations":[{"targetId":t["id"],"platform":t["platform"],"status":t["status"],"postId":t["post_id"],"postUrl":t["post_url"],"revision":t["revision"]} for t in targets]}
        return {"retentionState":state,"id":p["id"],"brandId":p["brand"],"title":p["title"],"revision":p["current_revision"],"contentHash":rev["content_hash"],"assets":assets,**doc,"published":publication["published"],"publicationSummary":publication}
