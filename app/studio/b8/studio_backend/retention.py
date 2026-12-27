"""B7: conservative opt-in local quarantine and separately confirmed purge.

Never scan or remove undocumented files. Keep source project files, covers, audio,
provider caches and analytics. Production cleanup requires a separate approved adapter.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime,timezone,timedelta
import uuid
from .core import *

DDL="""
CREATE TABLE IF NOT EXISTS retention_projects(
 brand TEXT NOT NULL,project_id TEXT NOT NULL,pinned INTEGER NOT NULL DEFAULT 0,
 days INTEGER NOT NULL DEFAULT 7,state TEXT NOT NULL DEFAULT 'active',updated_at TEXT NOT NULL,
 PRIMARY KEY(brand,project_id));
CREATE TABLE IF NOT EXISTS retention_plans(
 id TEXT PRIMARY KEY,brand TEXT NOT NULL,project_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
 manifest TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS retention_items(
 plan_id TEXT NOT NULL,brand TEXT NOT NULL,project_id TEXT NOT NULL,kind TEXT NOT NULL,asset_id TEXT NOT NULL,
 relpath TEXT NOT NULL,trash_relpath TEXT NOT NULL,sha256 TEXT NOT NULL,bytes INTEGER NOT NULL,
 status TEXT NOT NULL,PRIMARY KEY(plan_id,kind,asset_id));
"""
class Policy(Strict):
    pinned:bool
    days:int=Field(ge=7,le=365,strict=True)
@dataclass(frozen=True)
class CleanupConfig:
    enabled:bool=False
    confirmed_local_root:str=""
    @classmethod
    def from_env(cls):return cls(os.getenv("STUDIO_LOCAL_CLEANUP_ENABLED")=="1",os.getenv("STUDIO_CLEANUP_CONFIRMED_LOCAL_ROOT",""))
    def available(self,root):
        return bool(self.enabled and self.confirmed_local_root and Path(self.confirmed_local_root).resolve()==root.resolve() and root.resolve()!=Path("/") and os.getenv("STUDIO_ENV","development")=="development")
class Retention:
    def __init__(self,store,publishing,cfg=None):
        self.store=store;self.p=publishing;self.cfg=cfg or CleanupConfig.from_env()
        with store.tx(write=True) as db:db.executescript(DDL)
    def enabled(self):return self.cfg.available(self.store.settings.media_root)
    def _state(self,db,brand,pid):
        p=db.execute("SELECT * FROM retention_projects WHERE brand=? AND project_id=?",(brand,pid)).fetchone()
        return dict(p) if p else {"pinned":0,"days":7,"state":"active"}
    def set_policy(self,brand,pid,req):
        self.p.brand(brand)
        with self.store.tx(write=True) as db:
            self.store.project(db,brand,pid)
            if self._state(db,brand,pid)["state"]!="active":fail(409,"project_archived","Policy cannot change during archive.")
            db.execute("""INSERT INTO retention_projects VALUES(?,?,?,?,?,?) ON CONFLICT(brand,project_id)
              DO UPDATE SET pinned=excluded.pinned,days=excluded.days,updated_at=excluded.updated_at""",(brand,pid,int(req.pinned),req.days,"active",now()))
            return self._state(db,brand,pid)
    def _candidate(self,db,p,kind,a):
        root=self.store.settings.media_root
        path=self.store.verify_asset(p,a) if kind=="source" else path_at(root,a["relpath"])
        if path.stat().st_size!=a["bytes"] or file_hash(path)!=a["sha256"]:fail(409,"asset_changed","Media changed.")
        rel=path.relative_to(root).as_posix()
        if path.stat().st_nlink!=1:fail(409,"shared_media","Hard-linked media is not cleanup eligible.")
        # A file referenced by another row (including another role) is not disposable.
        refs=db.execute("""SELECT COUNT(*) FROM assets a JOIN projects p ON p.brand=a.brand AND p.id=a.project_id
              WHERE p.brand||'/'||p.folder||'/'||a.path=?""",(rel,)).fetchone()[0]
        refs+=db.execute("SELECT COUNT(*) FROM render_artifacts WHERE relpath=?",(rel,)).fetchone()[0]
        if refs!=1:fail(409,"shared_media","Media path is shared.")
        return {"kind":kind,"assetId":a["id"],"relpath":rel,"sha256":a["sha256"],"bytes":a["bytes"]}
    def _inspect(self,db,brand,pid,clock,verify_media=True):
        p=self.store.project(db,brand,pid);state=self._state(db,brand,pid)
        reasons=[];items=[]
        if state["state"]!="active":reasons.append("project_not_active")
        if state["pinned"]:reasons.append("pinned")
        targets=db.execute("""SELECT t.*,b.revision FROM publication_targets t JOIN publication_batches b ON b.id=t.batch_id
          WHERE t.brand=? AND b.project_id=?""",(brand,pid)).fetchall()
        if not targets:reasons.append("no_publications")
        elif any(t["status"]!="published" or not t["verified_at"] or not t["post_id"] or not t["post_url"] for t in targets):reasons.append("all_destinations_not_verified")
        else:
            if any(t["revision"]!=p["current_revision"] for t in targets):reasons.append("unpublished_or_mixed_revision")
            recent=max(max(datetime.fromisoformat(t["verified_at"]),datetime.fromisoformat(t["published_at"])) for t in targets)
            if clock<recent+timedelta(days=state["days"]):reasons.append("retention_period")
        if db.execute("SELECT 1 FROM render_jobs WHERE brand=? AND project_id=? AND status IN ('queued','running','cancelling','blocked')",(brand,pid)).fetchone():reasons.append("render_work_pending")
        if not reasons:
            try:
                for a in self.store.assets(db,brand,pid):
                    if a["role"]=="original_video":items.append(self._candidate(db,p,"source",a) if verify_media else {"bytes":a["bytes"]})
                for a in db.execute("SELECT * FROM render_artifacts WHERE brand=? AND project_id=? ORDER BY id",(brand,pid)):
                    items.append(self._candidate(db,p,"render",a) if verify_media else {"bytes":a["bytes"]})
                if not items:reasons.append("no_eligible_media")
            except (OSError,HTTPException):
                reasons.append("media_validation_or_shared_path");items=[]
        manifest={"brandId":brand,"projectId":pid,"revision":p["current_revision"],"days":state["days"],"publications":sorted([[t["id"],t["revision"],t["post_id"],t["verified_at"]] for t in targets]),"items":items}
        return {"state":state["state"],"pinned":bool(state["pinned"]),"retentionDays":state["days"],"eligible":not reasons,"reasons":reasons,
                "eligibleBytes":sum(x["bytes"] for x in items) if not reasons else 0,"manifest":manifest,"fingerprint":hash_obj(manifest),"executionAvailable":self.enabled()}
    def preview(self,brand,pid,clock=None):
        self.p.brand(brand)
        with self.store.tx() as db:return self._inspect(db,brand,pid,clock or datetime.now(timezone.utc))
    def estimate(self,brand,pid):
        self.p.brand(brand)
        with self.store.tx() as db:return self._inspect(db,brand,pid,datetime.now(timezone.utc),verify_media=False)["eligibleBytes"]
    def create_plan(self,brand,pid,clock=None):
        self.p.brand(brand)
        with self.store.tx(write=True) as db:
            check=self._inspect(db,brand,pid,clock or datetime.now(timezone.utc))
            if not check["eligible"]:fail(409,"cleanup_ineligible",",".join(check["reasons"]))
            plan=str(uuid.uuid4());at=now()
            db.execute("INSERT INTO retention_plans VALUES(?,?,?,?,?,?,?,?)",(plan,brand,pid,check["fingerprint"],stable(check["manifest"]),"planned",at,at))
            return {"planId":plan,**check}
    def _plan(self,db,plan,fingerprint):
        row=db.execute("SELECT * FROM retention_plans WHERE id=?",(plan,)).fetchone()
        if not row or row["brand"] not in self.store.settings.brands:fail(404,"cleanup_plan_missing","Plan unavailable.")
        if row["fingerprint"]!=fingerprint:fail(409,"cleanup_plan_conflict","Exact plan fingerprint is required.")
        return row
    def _mark(self,db,row,state,status):
        db.execute("UPDATE retention_projects SET state=?,updated_at=? WHERE brand=? AND project_id=?",(state,now(),row["brand"],row["project_id"]))
        db.execute("UPDATE retention_plans SET status=?,updated_at=? WHERE id=?",(status,now(),row["id"]))
    def _verify(self,rel,sha,n):
        p=path_at(self.store.settings.media_root,rel)
        if p.stat().st_nlink!=1 or p.stat().st_size!=n or file_hash(p)!=sha:fail(409,"cleanup_file_changed","Exact unshared media no longer available.")
        return p
    def quarantine(self,plan,fingerprint,clock=None):
        if not self.enabled():fail(503,"cleanup_disabled","Local cleanup must be explicitly enabled by operator.")
        root=self.store.settings.media_root
        # Persist reservation before any filesystem changes; crash means archiving, never auto-resume or purge.
        with self.store.tx(write=True) as db:
            row=self._plan(db,plan,fingerprint)
            if row["status"]!="planned":fail(409,"cleanup_plan_state","Only a fresh plan can be quarantined.")
            check=self._inspect(db,row["brand"],row["project_id"],clock or datetime.now(timezone.utc))
            if not check["eligible"] or check["fingerprint"]!=fingerprint:fail(409,"cleanup_plan_stale","Eligibility or media changed. Create a new plan.")
            db.execute("""INSERT INTO retention_projects VALUES(?,?,?,?,?,?) ON CONFLICT(brand,project_id)
              DO UPDATE SET state='archiving',updated_at=excluded.updated_at""",(row["brand"],row["project_id"],0,check["retentionDays"],"archiving",now()))
            self._mark(db,row,"archiving","quarantining")
            for i,a in enumerate(check["manifest"]["items"]):
                dest=f".studio-quarantine/{plan}/{i:04d}.media"
                db.execute("INSERT INTO retention_items VALUES(?,?,?,?,?,?,?,?,?,?)",(plan,row["brand"],row["project_id"],a["kind"],a["assetId"],a["relpath"],dest,a["sha256"],a["bytes"],"reserved"))
        try:
            base=root/".studio-quarantine"
            if base.is_symlink():raise ValueError("symlink")
            base.mkdir(mode=0o700,exist_ok=True)
            base=path_at(root,".studio-quarantine",directory=True)
            (base/plan).mkdir(mode=0o700,exist_ok=False)
            with self.store.tx() as db:items=[dict(i) for i in db.execute("SELECT * FROM retention_items WHERE plan_id=? ORDER BY trash_relpath",(plan,))]
            for i in items:
                source=self._verify(i["relpath"],i["sha256"],i["bytes"])
                dst=root/i["trash_relpath"]
                path_at(root,str(dst.parent.relative_to(root)),directory=True)
                if dst.exists() or dst.is_symlink():raise ValueError("quarantine destination exists")
                # Same-volume only; no fallback copy, no overwrite. Exclusive trusted storage required.
                if source.stat().st_dev!=dst.parent.stat().st_dev:raise ValueError("cross-device quarantine")
                os.rename(source,dst)
                self._verify(i["trash_relpath"],i["sha256"],i["bytes"])
                with self.store.tx(write=True) as db:
                    db.execute("UPDATE retention_items SET status='quarantined' WHERE plan_id=? AND kind=? AND asset_id=?",(plan,i["kind"],i["asset_id"]))
            with self.store.tx(write=True) as db:self._mark(db,row,"archived","quarantined")
            return {"planId":plan,"status":"quarantined","bytesReclaimed":0,"quarantinedBytes":sum(i["bytes"] for i in items)}
        except Exception:
            with self.store.tx(write=True) as db:self._mark(db,row,"needs_review","needs_review")
            fail(409,"cleanup_needs_review","Quarantine incomplete. Operator must reconcile original and quarantine locations. No automatic purge.")
    def purge(self,plan,fingerprint):
        if not self.enabled():fail(503,"cleanup_disabled","Local cleanup must be explicitly enabled by operator.")
        with self.store.tx(write=True) as db:
            row=self._plan(db,plan,fingerprint)
            if row["status"]!="quarantined" or self._state(db,row["brand"],row["project_id"])["state"]!="archived":fail(409,"cleanup_plan_state","Only a fully quarantined plan can be purged.")
            items=[dict(i) for i in db.execute("SELECT * FROM retention_items WHERE plan_id=? ORDER BY trash_relpath",(plan,))]
            for i in items:
                if i["status"]!="quarantined":fail(409,"cleanup_needs_review","Unexpected item state.")
                self._verify(i["trash_relpath"],i["sha256"],i["bytes"])
                if (self.store.settings.media_root/i["relpath"]).exists():fail(409,"cleanup_needs_review","Original path reappeared.")
            self._mark(db,row,"archiving","purging")
        try:
            for i in items:
                self._verify(i["trash_relpath"],i["sha256"],i["bytes"]).unlink()
                with self.store.tx(write=True) as db:
                    db.execute("UPDATE retention_items SET status='purged' WHERE plan_id=? AND kind=? AND asset_id=?",(plan,i["kind"],i["asset_id"]))
            with self.store.tx(write=True) as db:self._mark(db,row,"archived","purged")
            return {"planId":plan,"status":"purged","bytesReclaimed":sum(i["bytes"] for i in items)}
        except Exception:
            with self.store.tx(write=True) as db:self._mark(db,row,"needs_review","needs_review")
            fail(409,"cleanup_needs_review","Partial purge; operator reconciliation required.")
    def list_plans(self,brand,pid):
        self.p.brand(brand)
        with self.store.tx() as db:
            self.store.project(db,brand,pid)
            return {"plans":[{"planId":r["id"],"fingerprint":r["fingerprint"],"status":r["status"],"createdAt":r["created_at"],"updatedAt":r["updated_at"]} for r in db.execute("SELECT * FROM retention_plans WHERE brand=? AND project_id=? ORDER BY created_at DESC",(brand,pid))]}
