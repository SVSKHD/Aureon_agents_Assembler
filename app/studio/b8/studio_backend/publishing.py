"""B5: exact-revision destination intents, durable scheduling and verified publishing.

The actual social publisher is an explicitly configured Aureon bridge, not a browser/SDK
simulation. No credentials or live platform call by default.
"""
from __future__ import annotations
import json,math,os,re,time,uuid
from dataclasses import dataclass
from datetime import datetime,timezone
from urllib.parse import urlsplit
from contextlib import ExitStack
import httpx
from .core import *

PLATFORMS=("instagram","youtube","threads")
SAFE_CANCEL={"scheduled","failed"}
HOLD={"scheduled","sending","pending_verification","needs_review","failed"}
class Destination(Strict):
    account_id:str=Field(pattern=IDENT)
    at:datetime
    title:str|None=Field(default=None,max_length=200)
    caption:str|None=Field(default=None,max_length=10000)
class ScheduleRequest(Strict):
    approval_id:str=Field(pattern=IDENT)
    destinations:list[Destination]=Field(min_length=1,max_length=20)
    idempotency_key:str=Field(min_length=8,max_length=120)
    confirm_schedule:Literal[True]
class VerifiedAccount(Strict):
    id:str=Field(pattern=IDENT)
    platform:Literal["instagram","youtube","threads"]
    account_ref:str=Field(pattern=IDENT)
    display_name:str=Field(min_length=1,max_length=120)
    connected:bool
def utc_at(value:datetime):
    if value.tzinfo is None or value.utcoffset() is None:fail(422,"timezone_required","Scheduled time must contain a timezone offset.")
    return value.astimezone(timezone.utc)
def safe_https(s):
    try:u=urlsplit(s)
    except (ValueError,TypeError):return False
    return isinstance(s,str) and len(s)<=2048 and u.scheme=="https" and u.hostname and not u.username and not u.password
@dataclass(frozen=True)
class PublishConfig:
    url:str=""
    token:str=""
    enabled:bool=False
    bridge_confirmed:bool=False
    timeout:int=600
    @classmethod
    def from_env(cls):
        return cls(os.getenv("STUDIO_PUBLISH_BRIDGE_URL",""),os.getenv("STUDIO_PUBLISH_BRIDGE_TOKEN",""),
                   os.getenv("STUDIO_PUBLISH_ENABLED")=="1",os.getenv("STUDIO_PUBLISH_BRIDGE_CONFIRMED")=="1")
    @property
    def available(self):
        try:u=urlsplit(self.url)
        except ValueError:return False
        return bool(self.enabled and self.bridge_confirmed and len(self.token)>=24 and u.hostname and
            (u.scheme=="https" or (u.scheme=="http" and u.hostname in ("localhost","127.0.0.1","::1"))) and
            not u.username and not u.password and not u.query and not u.fragment)
DDL="""
CREATE TABLE IF NOT EXISTS social_accounts(
 brand TEXT NOT NULL, id TEXT NOT NULL, platform TEXT NOT NULL, account_ref TEXT NOT NULL,
 display_name TEXT NOT NULL, connected INTEGER NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(brand,id), UNIQUE(platform,account_ref));
CREATE TABLE IF NOT EXISTS publication_batches(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, project_id TEXT NOT NULL, revision INTEGER NOT NULL,
 approval_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
 created_at TEXT NOT NULL, UNIQUE(brand,idempotency_key));
CREATE TABLE IF NOT EXISTS publication_targets(
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, brand TEXT NOT NULL, account_id TEXT NOT NULL,
 account_ref TEXT NOT NULL, platform TEXT NOT NULL, at TEXT NOT NULL, due_epoch REAL NOT NULL,
 snapshot TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, attempts INTEGER NOT NULL DEFAULT 0,
 provider_ref TEXT, post_id TEXT, post_url TEXT, published_at TEXT, verified_at TEXT,
 next_verify_epoch REAL, updated_at TEXT NOT NULL,
 FOREIGN KEY(batch_id) REFERENCES publication_batches(id),
 UNIQUE(batch_id,account_id));
CREATE TABLE IF NOT EXISTS publication_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,target_id TEXT NOT NULL,event TEXT NOT NULL,
 detail TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS publication_due ON publication_targets(status,due_epoch);
CREATE TABLE IF NOT EXISTS calendar_outbox(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,brand TEXT NOT NULL,target_id TEXT NOT NULL,event TEXT NOT NULL,
 payload TEXT NOT NULL,created_at TEXT NOT NULL,ack_at TEXT);
"""

class Publishing:
    def __init__(self,store:Store,config:PublishConfig|None=None):
        self.store=store;self.cfg=config or PublishConfig.from_env();self.instagram=None
        with store.tx(write=True) as db:db.executescript(DDL)
    def brand(self,b):
        if b not in BRANDS or b not in self.store.settings.brands:fail(404,"brand_not_found","Brand unavailable.")
    def register_verified_account(self,brand,account:VerifiedAccount):
        """Trusted backend sync/CLI only; no public caller can assert OAuth connection."""
        self.brand(brand)
        with self.store.tx(write=True) as db:
            old=db.execute("SELECT * FROM social_accounts WHERE brand=? AND id=?",(brand,account.id)).fetchone()
            if old and (old["platform"]!=account.platform or old["account_ref"]!=account.account_ref):
                fail(409,"account_identity_conflict","Account identity is immutable. Register a new account ID.")
            alias=db.execute("SELECT * FROM social_accounts WHERE platform=? AND account_ref=?",(account.platform,account.account_ref)).fetchone()
            if alias and (alias["brand"]!=brand or alias["id"]!=account.id):fail(409,"account_already_registered","Platform account already registered.")
            db.execute("""INSERT INTO social_accounts VALUES(?,?,?,?,?,?,?) ON CONFLICT(brand,id)
             DO UPDATE SET display_name=excluded.display_name,connected=excluded.connected,updated_at=excluded.updated_at""",
             (brand,account.id,account.platform,account.account_ref,account.display_name,int(account.connected),now()))
    @property
    def available(self):
        return self.cfg.available or bool(self.instagram and self.instagram.cfg.can_publish)
    def account_available(self,db,a):
        if a["platform"]=="instagram" and self.instagram:
            m=self.instagram.metadata(db,a["brand"],a["id"])
            if m:return self.instagram.cfg.can_publish and m["connectionStatus"]=="connected"
        return self.cfg.available
    def accounts(self,brand):
        self.brand(brand)
        with self.store.tx() as db:
            result=[]
            for a in db.execute("SELECT * FROM social_accounts WHERE brand=? ORDER BY platform,id",(brand,)):
                m=self.instagram.metadata(db,brand,a["id"]) if self.instagram and a["platform"]=="instagram" else None
                result.append({"id":a["id"],"platform":a["platform"],"displayName":a["display_name"],"connected":bool(a["connected"]) and (not m or m["connectionStatus"]=="connected"),"publisherAvailable":self.account_available(db,a),**(m or {"connectionStatus":"connected" if a["connected"] else "not_connected","method":"operator_mapping"})})
            return {"accounts":result,"instagramOAuthAvailable":bool(self.instagram and self.instagram.cfg.available)}
    def _target(self,db,brand,tid):
        r=db.execute("SELECT * FROM publication_targets WHERE brand=? AND id=?",(brand,tid)).fetchone()
        if not r:fail(404,"publication_not_found","Publication unavailable.")
        return r
    def public(self,r):
        return {"targetId":r["id"],"batchId":r["batch_id"],"accountId":r["account_id"],"platform":r["platform"],
                "scheduledAt":r["at"],"status":r["status"],"reason":r["reason"],"attempts":r["attempts"],
                "postId":r["post_id"],"postUrl":r["post_url"],"publishedAt":r["published_at"],"verifiedAt":r["verified_at"],
                "caption":json.loads(r["snapshot"])["caption"],"title":json.loads(r["snapshot"])["title"]}
    def _event(self,db,tid,event,detail=None):
        db.execute("INSERT INTO publication_events(target_id,event,detail,created_at) VALUES(?,?,?,?)",(tid,event,stable(detail or {}),now()))
        row=db.execute("SELECT * FROM publication_targets WHERE id=?",(tid,)).fetchone()
        batch=db.execute("SELECT project_id,revision FROM publication_batches WHERE id=?",(row["batch_id"],)).fetchone()
        payload={**self.public(row),"brandId":row["brand"],"projectId":batch["project_id"],"revision":batch["revision"],"eventId":"studio-publish-"+tid}
        db.execute("INSERT INTO calendar_outbox(brand,target_id,event,payload,created_at) VALUES(?,?,?,?,?)",(row["brand"],tid,event,stable(payload),now()))
    def _asset_snapshot(self,db,approval):
        brand,pid,revision=approval["brand"],approval["project_id"],approval["revision"]
        p=self.store.project(db,brand,pid);r=self.store.revision(db,brand,pid,revision);doc=json.loads(r["doc"])
        if doc["renderRequired"]:
            ref=db.execute("SELECT * FROM render_approval_artifacts WHERE approval_id=?",(approval["id"],)).fetchone()
            if not ref:fail(409,"export_missing","Approved rendered artifact not registered.")
            a=db.execute("SELECT * FROM render_artifacts WHERE brand=? AND project_id=? AND id=?",(brand,pid,ref["artifact_id"])).fetchone()
            if not a or ref["sha256"]!=a["sha256"] or approval["content_hash"]!=hash_obj({"revisionHash":r["content_hash"],"renderSha256":a["sha256"]}):fail(409,"approval_integrity","Approved render identity mismatch.")
            video={"kind":"render","id":a["id"],"sha256":a["sha256"]}
        else:
            if approval["content_hash"]!=r["content_hash"]:fail(409,"approval_integrity","Approval is inconsistent with revision.")
            a=db.execute("SELECT * FROM assets WHERE brand=? AND project_id=? AND id=?",(brand,pid,doc["originalVideoAssetId"])).fetchone()
            if not a:fail(409,"asset_missing","Approved video missing.")
            video={"kind":"source","id":a["id"],"sha256":a["sha256"]}
        cover=None
        if doc["coverAssetId"]:
            a=db.execute("SELECT * FROM assets WHERE brand=? AND project_id=? AND id=?",(brand,pid,doc["coverAssetId"])).fetchone()
            if not a:fail(409,"asset_missing","Approved cover missing.")
            cover={"kind":"source","id":a["id"],"sha256":a["sha256"]}
        return {"projectId":pid,"revision":revision,"approvalHash":approval["content_hash"],"video":video,"cover":cover,"caption":doc["caption"],"title":p["title"]}
    def _path(self,db,brand,pid,asset):
        if asset["kind"]=="render":
            a=db.execute("SELECT * FROM render_artifacts WHERE brand=? AND project_id=? AND id=?",(brand,pid,asset["id"])).fetchone()
            if not a or a["sha256"]!=asset["sha256"]:fail(409,"asset_changed","Approved render no longer available.")
            p=path_at(self.store.settings.media_root,a["relpath"])
        else:
            a=db.execute("SELECT * FROM assets WHERE brand=? AND project_id=? AND id=?",(brand,pid,asset["id"])).fetchone()
            if not a or a["sha256"]!=asset["sha256"]:fail(409,"asset_changed","Approved media no longer available.")
            p=self.store.asset_path(self.store.project(db,brand,pid),a)
        if p.stat().st_size!=a["bytes"] or file_hash(p)!=asset["sha256"]:
            fail(409,"asset_changed","Approved media bytes changed.")
        return p
    def schedule(self,brand,req):
        self.brand(brand)
        dests=[{**d.model_dump(mode="json"),"at":utc_at(d.at).isoformat()} for d in req.destinations]
        digest=hash_obj({"approval_id":req.approval_id,"destinations":dests})
        if len({d.account_id for d in req.destinations})!=len(req.destinations):fail(422,"duplicate_destination","Select each account only once.")
        with self.store.tx(write=True) as db:
            existing=db.execute("SELECT * FROM publication_batches WHERE brand=? AND idempotency_key=?",(brand,req.idempotency_key)).fetchone()
            if existing:
                if existing["request_hash"]!=digest:fail(409,"idempotency_conflict","Schedule key was used for different content.")
                return self._batch(db,existing)
            approval=db.execute("SELECT * FROM approvals WHERE brand=? AND id=?",(brand,req.approval_id)).fetchone()
            if not approval:fail(409,"approval_required","An exact current revision approval is required.")
            p=self.store.project(db,brand,approval["project_id"])
            if p["current_revision"]!=approval["revision"]:fail(409,"revision_conflict","Approve the latest revision before scheduling.")
            # B7 will share this transaction gate for retained/archived projects.
            archived=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retention_projects'").fetchone()
            if archived and db.execute("SELECT 1 FROM retention_projects WHERE brand=? AND project_id=? AND state IN ('archiving','archived','needs_review')",(brand,p["id"])).fetchone():
                fail(409,"project_archived","Restore the project before scheduling.")
            snap=self._asset_snapshot(db,approval)
            self._path(db,brand,p["id"],snap["video"])
            if snap["cover"]:self._path(db,brand,p["id"],snap["cover"])
            bid=str(uuid.uuid4());at=now()
            db.execute("INSERT INTO publication_batches VALUES(?,?,?,?,?,?,?,?)",(bid,brand,p["id"],approval["revision"],approval["id"],req.idempotency_key,digest,at))
            for d in req.destinations:
                account=db.execute("SELECT * FROM social_accounts WHERE brand=? AND id=?",(brand,d.account_id)).fetchone()
                if not account or not account["connected"]:fail(409,"account_disconnected","Destination is not connected.")
                if self.instagram and account["platform"]=="instagram":
                    metadata=self.instagram.metadata(db,brand,account["id"])
                    if metadata and metadata["connectionStatus"]!="connected":fail(409,"reconnect_required","Reconnect the Instagram account first.")
                when=utc_at(d.at)
                # Same project/account may only be scheduled once unless prior target was cancelled.
                if db.execute("""SELECT 1 FROM publication_targets t JOIN publication_batches b ON t.batch_id=b.id
                    WHERE t.brand=? AND t.account_id=? AND b.project_id=? AND t.status!='cancelled'""",(brand,d.account_id,p["id"])).fetchone():
                    fail(409,"duplicate_publication","Project already has a destination intent for this account.")
                payload={**snap,"caption":d.caption if d.caption is not None else snap["caption"],"title":d.title if d.title is not None else snap["title"]}
                tid=str(uuid.uuid4())
                db.execute("""INSERT INTO publication_targets(id,batch_id,brand,account_id,account_ref,platform,at,due_epoch,snapshot,status,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(tid,bid,brand,d.account_id,account["account_ref"],account["platform"],when.isoformat(),when.timestamp(),stable(payload),"scheduled",at))
                self._event(db,tid,"scheduled")
            return self._batch(db,db.execute("SELECT * FROM publication_batches WHERE id=?",(bid,)).fetchone())
    def _batch(self,db,b):
        return {"batchId":b["id"],"projectId":b["project_id"],"revision":b["revision"],"approvalId":b["approval_id"],
                "publisherAvailable":self.available,"destinations":[self.public(r) for r in db.execute("SELECT * FROM publication_targets WHERE batch_id=? ORDER BY due_epoch,id",(b["id"],))]}
    def list(self,brand):
        self.brand(brand)
        with self.store.tx() as db:return {"batches":[self._batch(db,b) for b in db.execute("SELECT * FROM publication_batches WHERE brand=? ORDER BY created_at DESC",(brand,))]}
    def get(self,brand,tid):
        self.brand(brand)
        with self.store.tx() as db:return self.public(self._target(db,brand,tid))
    def cancel(self,brand,tid):
        self.brand(brand)
        with self.store.tx(write=True) as db:
            r=self._target(db,brand,tid)
            if r["status"] not in SAFE_CANCEL:
                if r["status"]=="cancelled":return self.public(r)
                fail(409,"not_cancellable","Already sent or uncertain; never assume remote cancellation.")
            db.execute("UPDATE publication_targets SET status='cancelled',reason=NULL,updated_at=? WHERE id=?",(now(),tid));self._event(db,tid,"cancelled")
            return self.public(self._target(db,brand,tid))
    def retry(self,brand,tid):
        self.brand(brand)
        with self.store.tx(write=True) as db:
            r=self._target(db,brand,tid)
            if r["status"]!="failed" or r["reason"]!="rejected_before_upload" or r["attempts"]>=3:
                fail(409,"retry_unsafe","Only confirmed pre-upload failures can be retried (maximum 3 attempts).")
            db.execute("UPDATE publication_targets SET status='scheduled',reason=NULL,due_epoch=?,updated_at=? WHERE id=?",(time.time(),now(),tid))
            self._event(db,tid,"retry_scheduled");return self.public(self._target(db,brand,tid))
    def calendar(self,brand):
        self.brand(brand)
        with self.store.tx() as db:
            return {"timezone":"Asia/Kolkata","events":[{**self.public(r),"eventId":"studio-publish-"+r["id"]} for r in db.execute("SELECT * FROM publication_targets WHERE brand=? ORDER BY due_epoch",(brand,))]}
    def outbox(self,brand):
        self.brand(brand)
        with self.store.tx() as db:return {"events":[{"sequence":r["seq"],"event":r["event"],"payload":json.loads(r["payload"])} for r in db.execute("SELECT * FROM calendar_outbox WHERE brand=? AND ack_at IS NULL ORDER BY seq LIMIT 100",(brand,))]}
    def ack_calendar(self,brand,seq):
        self.brand(brand)
        with self.store.tx(write=True) as db:
            r=db.execute("SELECT * FROM calendar_outbox WHERE brand=? AND seq=?",(brand,seq)).fetchone()
            if not r:fail(404,"calendar_event_not_found","Event unavailable.")
            db.execute("UPDATE calendar_outbox SET ack_at=COALESCE(ack_at,?) WHERE seq=?",(now(),seq))
            return {"acknowledged":True}
    def claim(self,clock=None):
        if not self.available:return None
        clock=time.time() if clock is None else clock
        with self.store.tx(write=True) as db:
            # One publisher worker in this local implementation. Remote sends are never replayed after ambiguity.
            if db.execute("SELECT 1 FROM publication_targets WHERE status='sending' AND brand IN ("+",".join("?" for _ in self.store.settings.brands)+") LIMIT 1",tuple(self.store.settings.brands)).fetchone():return None
            rows=db.execute("""SELECT * FROM publication_targets WHERE (status='scheduled' AND due_epoch<=?) OR
                (status='pending_verification' AND next_verify_epoch<=?) ORDER BY due_epoch,id""",(clock,clock)).fetchall()
            r=None;account=None
            for candidate in rows:
                if candidate["brand"] not in self.store.settings.brands:continue
                a=db.execute("SELECT * FROM social_accounts WHERE brand=? AND id=?",(candidate["brand"],candidate["account_id"])).fetchone()
                # Only a worker configured for this destination can claim it.
                if a and a["connected"] and not self.account_available(db,a):continue
                r=candidate;account=a;break
            if not r:return None
            mode="verify" if r["status"]=="pending_verification" else "upload"
            if not account or not account["connected"] or account["account_ref"]!=r["account_ref"]:
                db.execute("UPDATE publication_targets SET status=?,reason=?,updated_at=? WHERE id=?",("needs_review" if mode=="verify" else "failed","account_disconnected",now(),r["id"]))
                self._event(db,r["id"],"account_disconnected");return None
            db.execute("UPDATE publication_targets SET status='sending',attempts=attempts+?,updated_at=? WHERE id=?",(int(mode=="upload"),now(),r["id"]))
            self._event(db,r["id"],"sending",{"mode":mode})
            return {**dict(r),"mode":mode}
    def recover_interrupted(self,brand,tid):
        """Trusted operator only, after confirming no live worker can still upload."""
        self.brand(brand)
        with self.store.tx(write=True) as db:
            r=self._target(db,brand,tid)
            if r["status"]!="sending":fail(409,"not_interrupted","Only an interrupted sending state can be recovered.")
            db.execute("UPDATE publication_targets SET status='needs_review',reason='interrupted_worker_unknown_outcome',updated_at=? WHERE id=?",(now(),tid))
            self._event(db,tid,"needs_review",{"reason":"interrupted_worker_unknown_outcome"})
            return self.public(self._target(db,brand,tid))
    def finish(self,r,status,reason=None,data=None):
        data=data or {}
        with self.store.tx(write=True) as db:
            cur=self._target(db,r["brand"],r["id"])
            if cur["status"]!="sending":return
            db.execute("""UPDATE publication_targets SET status=?,reason=?,provider_ref=COALESCE(?,provider_ref),post_id=COALESCE(?,post_id),
               post_url=COALESCE(?,post_url),published_at=COALESCE(?,published_at),verified_at=COALESCE(?,verified_at),
               next_verify_epoch=?,updated_at=? WHERE id=?""",
               (status,reason,data.get("providerRef"),data.get("postId"),data.get("postUrl"),data.get("publishedAt"),data.get("verifiedAt"),
                time.time()+60 if status=="pending_verification" else None,now(),r["id"]))
            self._event(db,r["id"],status,{"reason":reason})

class PublishBridge:
    def __init__(self,cfg,transport=None):self.cfg=cfg;self.transport=transport
    def invoke(self,r,snapshot,video=None,cover=None):
        c=self.cfg
        envelope={"operation":r["mode"],"idempotencyKey":r["id"],"accountRef":r["account_ref"],"platform":r["platform"],
                  "providerRef":r["provider_ref"],"snapshot":snapshot}
        with httpx.Client(timeout=c.timeout,follow_redirects=False,trust_env=False,transport=self.transport) as client, ExitStack() as stack:
            files={}
            if video:files["video"]=(video.name,stack.enter_context(video.open("rb")),"application/octet-stream")
            if cover:files["cover"]=(cover.name,stack.enter_context(cover.open("rb")),"application/octet-stream")
            kwargs={"data":{"request":stable(envelope)},"files":files} if files else {"json":envelope}
            with client.stream("POST",c.url,headers={"Authorization":"Bearer "+c.token,"Idempotency-Key":r["id"]},**kwargs) as resp:
                resp.raise_for_status();data=b""
                for chunk in resp.iter_bytes():
                    data+=chunk
                    if len(data)>256*1024:raise ValueError("publish response too large")
                return json.loads(data)

class PublishWorker:
    def __init__(self,service:Publishing,bridge=None):self.s=service;self.bridge=bridge or PublishBridge(service.cfg)
    def run_once(self):
        s=self.s;r=s.claim()
        if not r:return False
        invoked=False
        try:
            snap=json.loads(r["snapshot"]);video=cover=None
            if r["mode"]=="upload":
                with s.store.tx() as db:
                    video=s._path(db,r["brand"],snap["projectId"],snap["video"])
                    if snap["cover"]:cover=s._path(db,r["brand"],snap["projectId"],snap["cover"])
            invoked=True
            data=self.bridge.invoke(r,snap,video,cover)
            if not isinstance(data,dict):raise ValueError("invalid bridge result")
            state=data.get("status")
            # Provider must echo identity to avoid accidentally accepting another account's result.
            if data.get("accountRef")!=r["account_ref"] or data.get("platform")!=r["platform"]:raise ValueError("wrong destination")
            if r["mode"]=="verify" and data.get("providerRef")!=r["provider_ref"]:raise ValueError("wrong provider reference")
            if state=="rejected_before_upload" and r["mode"]=="upload" and data.get("uploadStarted") is False:
                s.finish(r,"failed","rejected_before_upload");return True
            if state=="pending_verification" and isinstance(data.get("providerRef"),str) and re.fullmatch(IDENT,data["providerRef"]):
                s.finish(r,"pending_verification",data={"providerRef":data["providerRef"]});return True
            if state=="published" and data.get("verified") is True and isinstance(data.get("postId"),str) and re.fullmatch(IDENT,data["postId"]) and safe_https(data.get("postUrl")):
                # Do not accept a changed source as verified even if bridge reports success.
                if r["mode"]=="upload":
                    with s.store.tx() as db:
                        s._path(db,r["brand"],snap["projectId"],snap["video"])
                        if snap["cover"]:s._path(db,r["brand"],snap["projectId"],snap["cover"])
                published_dt=utc_at(datetime.fromisoformat(data["publishedAt"]))
                if published_dt.timestamp()>time.time()+300:raise ValueError("future publication")
                published=published_dt.isoformat()
                s.finish(r,"published",data={"postId":data["postId"],"postUrl":data["postUrl"],"publishedAt":published,"verifiedAt":now()});return True
            raise ValueError("unverified result")
        except Exception:
            s.finish(r,"needs_review" if invoked or r["mode"]=="verify" else "failed","uncertain_provider_outcome" if invoked or r["mode"]=="verify" else "local_media_validation_failed")
        return True
