"""B3: brand-scoped, cache-first provider jobs behind an operator-configured Aureon bridge.

No direct provider keys, no live calls in HTTP handlers or MCP. Separate worker requires
explicit approval and an audited bridge that enforces approved budget before invocation.
"""
from __future__ import annotations
import base64, binascii, hashlib, io, math, os, re, subprocess, tempfile, uuid, shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
import httpx
from PIL import Image, UnidentifiedImageError
from pydantic import Field, model_validator
from .core import *

MAX_MEDIA=20*1024*1024
MAX_RESPONSE=30*1024*1024

class VoiceRequest(Strict):
    text:str=Field(min_length=1,max_length=2000)
    voice_id:str=Field(pattern=IDENT)
    language:str=Field(min_length=2,max_length=20,pattern=r"^[A-Za-z0-9_-]+$")
    speed:float=Field(default=1,ge=.5,le=2)
    style:str=Field(default="",max_length=500)
    pronunciations:dict[str,str]=Field(default_factory=dict,max_length=100)
    format:Literal["mp3","wav"]="mp3"
    variant:str=Field(default="",max_length=80)
    idempotency_key:str=Field(min_length=8,max_length=120)
    @model_validator(mode="after")
    def validate_dict(self):
        if any(not k.strip() or len(k)>100 or len(v)>200 for k,v in self.pronunciations.items()):
            raise ValueError("Invalid pronunciation dictionary.")
        return self

class VisualRequest(Strict):
    prompt:str=Field(min_length=1,max_length=12000)
    size:Literal["1024x1024","1024x1536","1536x1024"]="1024x1536"
    quality:Literal["low","medium","high"]="high"
    format:Literal["png","jpeg"]="png"
    variant:str=Field(default="",max_length=80)
    idempotency_key:str=Field(min_length=8,max_length=120)

class ProviderApproval(Strict):
    confirm_provider_call:Literal[True]
    max_cost_usd:float=Field(ge=0,le=100)
    max_characters:int|None=Field(default=None,ge=0,le=20000)

@dataclass(frozen=True)
class ProviderConfig:
    url:str=""
    token:str=""
    enabled:bool=False
    budget_enforcement_confirmed:bool=False
    voice_version:str=""
    image_model:str=""
    timeout_sec:int=180
    @classmethod
    def from_env(cls):
        return cls(os.getenv("STUDIO_AUREON_PROVIDER_URL",""),os.getenv("STUDIO_AUREON_PROVIDER_TOKEN",""),
            os.getenv("STUDIO_PROVIDER_ENABLED")=="1",os.getenv("STUDIO_PROVIDER_BUDGET_ENFORCEMENT_CONFIRMED")=="1",
            os.getenv("STUDIO_VOICE_VERSION",""),os.getenv("STUDIO_IMAGE_MODEL",""))
    def available(self,kind):
        try:u=urlsplit(self.url)
        except ValueError:return False
        # Fixed operator-supplied URL; never from a project, model output or API request. No redirects.
        scheme_ok=u.scheme=="https" or (u.scheme=="http" and u.hostname in ("127.0.0.1","::1","localhost"))
        return bool(self.enabled and self.budget_enforcement_confirmed and len(self.token)>=24 and scheme_ok
                    and u.hostname and not u.username and not u.password and not u.query and not u.fragment
                    and (self.voice_version if kind=="voice" else self.image_model))
    def version(self,kind):return self.voice_version if kind=="voice" else self.image_model

DDL="""
CREATE TABLE IF NOT EXISTS provider_jobs(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL,
 provider TEXT NOT NULL, model_version TEXT NOT NULL, request_json TEXT NOT NULL,
 status TEXT NOT NULL, reason TEXT, approved_budget REAL, approved_characters INTEGER,
 asset_id TEXT, usage_json TEXT, provider_request_id TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at REAL,
 UNIQUE(brand,kind,fingerprint));
CREATE TABLE IF NOT EXISTS provider_keys(
 brand TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL, job_id TEXT NOT NULL,
 PRIMARY KEY(brand,key), FOREIGN KEY(job_id) REFERENCES provider_jobs(id));
CREATE TABLE IF NOT EXISTS generated_assets(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL,
 relpath TEXT NOT NULL, mime TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL,
 created_at TEXT NOT NULL, UNIQUE(brand,kind,fingerprint));
CREATE TABLE IF NOT EXISTS provider_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, event TEXT NOT NULL,
 detail TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(job_id) REFERENCES provider_jobs(id));
"""

class ProviderService:
    def __init__(self,store:Store,config:ProviderConfig|None=None):
        self.store=store;self.config=config or ProviderConfig.from_env()
        with store.tx(write=True) as db:db.executescript(DDL)
    def brand_check(self,brand):
        if brand not in BRANDS or brand not in self.store.settings.brands:fail(404,"brand_not_found","Brand unavailable.")
    def row(self,db,brand,jid):
        r=db.execute("SELECT * FROM provider_jobs WHERE brand=? AND id=?",(brand,jid)).fetchone()
        if not r:fail(404,"provider_job_not_found","Provider job does not exist in this brand.")
        return r
    def event(self,db,jid,event,detail=None):
        db.execute("INSERT INTO provider_events(job_id,event,detail,created_at) VALUES(?,?,?,?)",(jid,event,stable(detail or {}),now()))
    def public(self,r,cache_hit=False):
        return {"jobId":r["id"],"kind":r["kind"],"provider":r["provider"],"modelVersion":r["model_version"],"status":r["status"],"reason":r["reason"],
                "cacheHit":cache_hit,"assetId":r["asset_id"],"usage":json.loads(r["usage_json"]) if r["usage_json"] else None,
                "requiresApproval":r["status"] in ("awaiting_approval","blocked"),"providerRequestId":r["provider_request_id"],
                "createdAt":r["created_at"],"updatedAt":r["updated_at"]}
    def asset_row(self,db,brand,aid):
        a=db.execute("SELECT * FROM generated_assets WHERE brand=? AND id=?",(brand,aid)).fetchone()
        if not a:fail(404,"asset_not_found","Generated asset not found in this brand.")
        return a
    def asset_path(self,a):
        p=path_at(self.store.settings.media_root,a["relpath"])
        if p.stat().st_size!=a["bytes"] or file_hash(p)!=a["sha256"]:
            fail(409,"asset_changed","Generated asset is missing/corrupt; never regenerate automatically.")
        return p
    def request(self,brand,kind,req):
        self.brand_check(brand)
        if kind not in ("voice","image"):fail(422,"invalid_provider_kind","Unsupported provider kind.")
        payload=req.model_dump(exclude={"idempotency_key"})
        provider="ai-awaaz" if kind=="voice" else "openai"
        version=self.config.version(kind) or "unconfigured"
        # Model and provider versions and exact submitted pronunciation/style/text settings are part of the cache key.
        fingerprint=hash_obj({"brand":brand,"kind":kind,"provider":provider,"modelVersion":version,"payload":payload})
        with self.store.tx(write=True) as db:
            key=db.execute("SELECT * FROM provider_keys WHERE brand=? AND key=?",(brand,req.idempotency_key)).fetchone()
            if key:
                if key["fingerprint"]!=fingerprint:fail(409,"idempotency_conflict","Generation key was already used for different settings.")
                row=self.row(db,brand,key["job_id"])
                if row["status"]=="done":self.asset_path(self.asset_row(db,brand,row["asset_id"]))
                return self.public(row,row["status"]=="done")
            row=db.execute("SELECT * FROM provider_jobs WHERE brand=? AND kind=? AND fingerprint=?",(brand,kind,fingerprint)).fetchone()
            if row:
                if row["status"]=="done":
                    self.asset_path(self.asset_row(db,brand,row["asset_id"]))
                    self.event(db,row["id"],"cache_hit",{"providerInvoked":False})
                db.execute("INSERT INTO provider_keys VALUES(?,?,?,?)",(brand,req.idempotency_key,fingerprint,row["id"]))
                return self.public(row,row["status"]=="done")
            jid=str(uuid.uuid4());available=self.config.available(kind)
            status="awaiting_approval" if available else "blocked"
            reason=None if available else "Aureon provider bridge is not configured and explicitly enabled."
            at=now()
            db.execute("""INSERT INTO provider_jobs(id,brand,kind,fingerprint,provider,model_version,request_json,status,reason,created_at,updated_at)
             VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(jid,brand,kind,fingerprint,provider,version,stable(payload),status,reason,at,at))
            db.execute("INSERT INTO provider_keys VALUES(?,?,?,?)",(brand,req.idempotency_key,fingerprint,jid))
            self.event(db,jid,status,{"providerInvoked":False,"estimatedCharacters":len(payload["text"]) if kind=="voice" else None})
            return self.public(self.row(db,brand,jid))
    def approve(self,brand,jid,req):
        self.brand_check(brand)
        with self.store.tx(write=True) as db:
            r=self.row(db,brand,jid)
            if r["status"] not in ("awaiting_approval","blocked"):fail(409,"not_awaiting_approval","Only a new awaiting-approval job can be authorized.")
            if not self.config.available(r["kind"]) or self.config.version(r["kind"])!=r["model_version"]:
                fail(409,"provider_changed","Provider configuration changed; create a new versioned request.")
            payload=json.loads(r["request_json"])
            if r["kind"]=="voice" and (req.max_characters is None or req.max_characters<len(payload["text"])):
                fail(422,"character_budget_too_small","Approve a character budget at least as large as narration.")
            db.execute("UPDATE provider_jobs SET status='queued',approved_budget=?,approved_characters=?,updated_at=? WHERE id=?",
                       (req.max_cost_usd,req.max_characters,now(),jid))
            self.event(db,jid,"approved",{"maxCostUsd":req.max_cost_usd,"maxCharacters":req.max_characters,"providerInvoked":False})
            return self.public(self.row(db,brand,jid))
    def get(self,brand,jid):
        self.brand_check(brand)
        with self.store.tx() as db:return self.public(self.row(db,brand,jid))
    def events(self,brand,jid):
        self.brand_check(brand)
        with self.store.tx() as db:
            self.row(db,brand,jid)
            return {"events":[{"id":r["seq"],"event":r["event"],"at":r["created_at"],**json.loads(r["detail"])} for r in db.execute("SELECT * FROM provider_events WHERE job_id=? ORDER BY seq",(jid,))]}
    def assets(self,brand):
        self.brand_check(brand)
        with self.store.tx() as db:
            return {"assets":[self.asset_public(a) for a in db.execute("SELECT * FROM generated_assets WHERE brand=? ORDER BY created_at DESC",(brand,))]}
    def asset_public(self,a):
        return {"assetId":a["id"],"kind":a["kind"],"mime":a["mime"],"bytes":a["bytes"],"sha256":a["sha256"],"url":f"/api/v1/studio/brands/{a['brand']}/generated-assets/{a['id']}"}
    def stage_asset(self,brand,jid,aid):
        """Only for an active, authorized B2 job. Deterministic bounded copy, no provider call."""
        self.brand_check(brand)
        with self.store.tx(write=True) as db:
            j=db.execute("SELECT * FROM jobs WHERE id=? AND brand=?",(jid,brand)).fetchone()
            if not j or j["status"]!="running":fail(409,"job_not_running","Asset attachment requires an active creative job of this brand.")
            a=self.asset_row(db,brand,aid)
            original=self.asset_path(a)
            output=path_at(self.store.settings.media_root,".studio-staging/"+jid+"/output",directory=True)
            folder=output/"generated"
            folder.mkdir(mode=0o700,exist_ok=True)
            folder=path_at(output,"generated",directory=True)
            name=a["id"]+original.suffix
            destination=folder/name
            if destination.exists() or destination.is_symlink():
                path=path_at(folder,name)
                if file_hash(path)!=a["sha256"]:fail(409,"asset_attachment_conflict","Existing attachment differs from cache.")
            else:
                # exclusive create; no hardlinks/symlinks. Only this bounded generated asset is copied.
                with original.open("rb") as src,destination.open("xb") as dst:shutil.copyfileobj(src,dst,1024*1024)
                if file_hash(destination)!=a["sha256"]:fail(409,"asset_attachment_conflict","Attachment verification failed.")
            return {"assetId":aid,"relativePath":"generated/"+name,"sha256":a["sha256"],"role":"narration" if a["kind"]=="voice" else "image","providerInvoked":False}
    def usage(self,brand):
        self.brand_check(brand)
        with self.store.tx() as db:
            rows=list(db.execute("SELECT * FROM provider_jobs WHERE brand=?",(brand,)))
            hits=db.execute("SELECT COUNT(*) FROM provider_events e JOIN provider_jobs j ON j.id=e.job_id WHERE j.brand=? AND e.event='cache_hit'",(brand,)).fetchone()[0]
            # Known usage only; no invented charges for uncertain or incomplete calls.
            known=[x for r in rows if r["usage_json"] and isinstance((x:=json.loads(r["usage_json"])),dict)]
            return {"jobs":len(rows),"cacheHits":hits,"awaitingApproval":sum(r["status"]=="awaiting_approval" for r in rows),
                "uncertainJobs":sum(r["status"] in ("needs_review","running") for r in rows),
                "knownCharacters":sum(x.get("characters",0) or 0 for x in known),
                "knownImages":sum(x.get("images",0) or 0 for x in known),
                "knownCostUsd":round(sum(x.get("costUsd",0) or 0 for x in known),6),
                "unknownCostJobs":sum(r["status"] in ("done","needs_review","running") and (not r["usage_json"] or not isinstance(json.loads(r["usage_json"]),dict) or json.loads(r["usage_json"]).get("costUsd") is None) for r in rows),
                "note":"Provider-reported known usage only; not a billing statement."}
    def claim(self):
        with self.store.tx(write=True) as db:
            if any(x["brand"] in self.store.settings.brands for x in db.execute("SELECT brand FROM provider_jobs WHERE status='running'")):return None
            rows=db.execute("SELECT * FROM provider_jobs WHERE status='queued' ORDER BY created_at,id").fetchall()
            r=next((x for x in rows if x["brand"] in self.store.settings.brands),None)
            if not r:return None
            if not self.config.available(r["kind"]) or r["model_version"]!=self.config.version(r["kind"]):
                db.execute("UPDATE provider_jobs SET status='needs_review',reason=?,updated_at=? WHERE id=?",("Provider configuration changed before call; generation not started.",now(),r["id"]))
                self.event(db,r["id"],"needs_review",{"providerInvoked":False});return None
            db.execute("UPDATE provider_jobs SET status='running',started_at=?,updated_at=? WHERE id=?",(datetime.now(timezone.utc).timestamp(),now(),r["id"]))
            self.event(db,r["id"],"running",{"attempt":1,"providerCallIntent":True})
            return dict(r)

def validate_media(content,mime,kind,fmt,requested_size=None):
    expected={"mp3":"audio/mpeg","wav":"audio/wav","png":"image/png","jpeg":"image/jpeg"}[fmt]
    if mime!=expected or not content or len(content)>MAX_MEDIA:raise ValueError("bad_media_type_or_size")
    if kind=="image":
        expected_fmt={"png":"PNG","jpeg":"JPEG"}[fmt]
        with Image.open(io.BytesIO(content)) as im:
            if im.format!=expected_fmt or im.width*im.height>16_000_000:raise ValueError("invalid_image")
            if requested_size and im.size!=tuple(map(int,requested_size.split("x"))):raise ValueError("image_dimensions_mismatch")
            im.verify()
        with Image.open(io.BytesIO(content)) as im:im.load()
    else:
        import shutil
        exe=shutil.which("ffprobe")
        if not exe:raise ValueError("ffprobe_unavailable")
        with tempfile.NamedTemporaryFile(suffix="."+fmt) as tmp:
            tmp.write(content);tmp.flush()
            p=subprocess.run([exe,"-v","error","-protocol_whitelist","file,pipe","-show_entries","format=duration,format_name:stream=codec_type,codec_name","-of","json",tmp.name],capture_output=True,timeout=15,check=True)
            probe=json.loads(p.stdout)
            if not any(s.get("codec_type")=="audio" for s in probe.get("streams",[])):raise ValueError("not_audio")
            if any(s.get("codec_type")!="audio" for s in probe.get("streams",[])):raise ValueError("unexpected_stream")
            duration=float(probe["format"]["duration"])
            if not math.isfinite(duration) or duration<=0:raise ValueError("invalid_audio_duration")
            if fmt not in probe["format"]["format_name"].split(","):raise ValueError("audio_format_mismatch")

class HttpBridge:
    """Aureon normalized contract. Explicit fixed origin; no direct AI Awaaz API assumptions."""
    def __init__(self,config:ProviderConfig,transport=None):
        self.config=config;self.transport=transport
    def invoke(self,job,payload):
        c=self.config
        with httpx.Client(timeout=c.timeout_sec,follow_redirects=False,trust_env=False,transport=self.transport) as client:
            with client.stream("POST",c.url,headers={"Authorization":"Bearer "+c.token,"Idempotency-Key":job["id"]},
                    json={"jobId":job["id"],"kind":job["kind"],"provider":job["provider"],"modelVersion":job["model_version"],
                          "input":payload,"maxCostUsd":job["approved_budget"],"maxCharacters":job["approved_characters"],"budgetEnforcementRequired":True}) as r:
                r.raise_for_status()
                total=0;pieces=[]
                for b in r.iter_bytes():
                    total+=len(b)
                    if total>MAX_RESPONSE:raise ValueError("provider_response_too_large")
                    pieces.append(b)
                data=json.loads(b"".join(pieces))
        return data

class ProviderWorker:
    def __init__(self,service:ProviderService,bridge:HttpBridge|None=None):
        self.service=service;self.bridge=bridge or HttpBridge(service.config)
    def run_once(self):
        s=self.service
        job=s.claim()
        if not job:return False
        jid=job["id"];payload=json.loads(job["request_json"]);usage=None;request_id=None
        try:
            data=self.bridge.invoke(job,payload)
            if not isinstance(data,dict):raise ValueError("invalid_provider_response")
            # Keep reported usage even for an uncertain/invalid artifact.
            raw=data.get("usage")
            if isinstance(raw,dict):
                usage={}
                for k in ("characters","images","inputTokens","outputTokens"):
                    n=raw.get(k)
                    if type(n)==int and 0<=n<=10**12:usage[k]=n
                cost=raw.get("costUsd")
                usage["costUsd"]=cost if type(cost) in (int,float) and math.isfinite(cost) and 0<=cost<=10**6 else None
            provided=data.get("providerRequestId")
            if isinstance(provided,str) and re.fullmatch(IDENT,provided):request_id=provided
            if data.get("budgetEnforced") is not True:raise ValueError("budget_not_confirmed")
            if usage and usage["costUsd"] is not None and usage["costUsd"]>job["approved_budget"]:raise ValueError("budget_exceeded")
            if job["kind"]=="voice" and usage and usage.get("characters",0)>(job["approved_characters"] or 0):raise ValueError("character_budget_exceeded")
            if not request_id:raise ValueError("missing_provider_request_id")
            b64=data.get("dataBase64")
            if not isinstance(b64,str) or len(b64)>((MAX_MEDIA+2)//3)*4:raise ValueError("media_too_large")
            content=base64.b64decode(b64,validate=True)
            mime=data.get("mime")
            validate_media(content,mime,job["kind"],payload["format"],payload.get("size"))
            root=s.store.settings.media_root
            # Cache assets are stored once under a fixed, brand-scoped server-owned directory.
            for part in (".studio-generated",job["brand"],job["kind"]):
                (root/part).mkdir(mode=0o700,exist_ok=True)
                root=path_at(root,part,directory=True)
            # Fingerprint-named immutable file; exclusive create and do not overwrite.
            path=root/(job["fingerprint"]+"."+payload["format"])
            with path.open("xb") as f:f.write(content);f.flush();os.fsync(f.fileno())
            rel=path.relative_to(s.store.settings.media_root).as_posix()
            aid="generated-"+str(uuid.uuid4())
            with s.store.tx(write=True) as db:
                db.execute("INSERT INTO generated_assets VALUES(?,?,?,?,?,?,?,?,?)",(aid,job["brand"],job["kind"],job["fingerprint"],rel,mime,hashlib.sha256(content).hexdigest(),len(content),now()))
                db.execute("UPDATE provider_jobs SET status='done',asset_id=?,usage_json=?,provider_request_id=?,updated_at=? WHERE id=?",(aid,stable(usage),request_id,now(),jid))
                s.event(db,jid,"done",{"assetId":aid,"providerInvoked":True})
        except Exception:
            # Never assume failure means free; do not auto-retry timeouts/malformed results or spend again.
            with s.store.tx(write=True) as db:
                db.execute("UPDATE provider_jobs SET status='needs_review',reason=?,usage_json=?,provider_request_id=?,updated_at=? WHERE id=?",
                    ("Provider response, budget or artifact validation failed; possible charge. No automatic retry.",stable(usage) if usage is not None else None,request_id,now(),jid))
                s.event(db,jid,"needs_review",{"providerCallUncertain":True})
        return True

    def quarantine_stale(self,older_than_sec=600):
        # No automatic release of a possibly still-running request. Operator verifies provider status.
        if older_than_sec<300:raise ValueError("Use at least 300s for provider stale threshold.")
        with self.service.store.tx() as db:
            return [x["id"] for x in db.execute("SELECT id,brand FROM provider_jobs WHERE status='running' AND started_at<?",(datetime.now(timezone.utc).timestamp()-older_than_sec,)) if x["brand"] in self.service.store.settings.brands]
