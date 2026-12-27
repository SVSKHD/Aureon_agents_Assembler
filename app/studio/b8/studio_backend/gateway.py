"""Durable local B2 job control. API never spawns a process; the operator worker does."""
from __future__ import annotations
import os, stat, time, uuid
from dataclasses import dataclass
from pathlib import Path
from .core import *

TERMINAL={"blocked","done","failed","cancelled","needs_review"}
ACTIVE={"starting","running","cancelling","finalizing"}

@dataclass(frozen=True)
class RunnerConfig:
    launcher: Path | None=None
    isolation_confirmed: bool=False
    billing_mode: str=""
    timeout_sec: int=7200
    max_queued: int=20

    @classmethod
    def from_env(cls):
        candidate=os.environ.get("STUDIO_CLAUDE_LAUNCHER")
        try: timeout=int(os.environ.get("STUDIO_CLAUDE_TIMEOUT_SEC","7200"))
        except ValueError: timeout=7200
        return cls(Path(candidate) if candidate else None,
                   os.environ.get("STUDIO_CLAUDE_ISOLATION_CONFIRMED")=="1",
                   os.environ.get("STUDIO_CLAUDE_BILLING_MODE",""),
                   max(10,min(timeout,21600)))

    @property
    def available(self):
        # These are operator attestations, not an OS sandbox implementation.
        if not self.launcher or not self.launcher.is_absolute() or not self.isolation_confirmed or self.billing_mode!="subscription-confirmed":
            return False
        try:
            st=self.launcher.stat()
            return (not self.launcher.is_symlink() and stat.S_ISREG(st.st_mode) and
                    os.access(self.launcher,os.X_OK) and not st.st_mode & 0o022 and
                    st.st_uid in {0,os.getuid()})
        except OSError: return False

class Gateway:
    def __init__(self,store:Store,config:RunnerConfig):
        self.store,self.config=store,config
        # Additive B1 -> B2 migration, safe to reopen existing SQLite dev DB.
        with self.store.tx(write=True) as db:
            cols={r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
            for name,sqltype in {
                "updated_at":"TEXT","worker_id":"TEXT","heartbeat":"REAL","session_id":"TEXT",
                "result_project_id":"TEXT","result_revision":"INTEGER","execution_started":"INTEGER NOT NULL DEFAULT 0",
                "unknown_execution":"INTEGER NOT NULL DEFAULT 0","exit_code":"INTEGER","usage_json":"TEXT",
                "folder":"TEXT","billing_mode":"TEXT"
            }.items():
                if name not in cols: db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {sqltype}")
            db.execute("UPDATE jobs SET updated_at=created_at WHERE updated_at IS NULL")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs(status,created_at)")
    @property
    def available(self): return self.config.available
    def _event(self,db,jid,event,body):
        db.execute("INSERT INTO job_events(job_id,event,payload,created_at) VALUES(?,?,?,?)",(jid,event,stable(body),now()))
    def _row(self,db,brand,jid):
        j=db.execute("SELECT * FROM jobs WHERE brand=? AND id=?",(brand,jid)).fetchone()
        if not j: fail(404,"job_not_found","Job does not exist in this brand.")
        return j
    def public(self,j):
        return {"jobId":j["id"],"status":j["status"],"reason":j["reason"],"executionStarted":bool(j["execution_started"]),
                "sessionId":j["session_id"],"projectId":j["result_project_id"],"projectRevision":j["result_revision"],
                "usage":json.loads(j["usage_json"]) if j["usage_json"] else None,
                "exitCode":j["exit_code"],"createdAt":j["created_at"],"updatedAt":j["updated_at"],
                "billingMode":j["billing_mode"],
                "folder":j["folder"] if j["result_project_id"] is not None else None}
    def submit(self,brand,req):
        request=req.model_dump(); digest=hash_obj(request)
        with self.store.tx(write=True) as db:
            existing=db.execute("SELECT * FROM jobs WHERE brand=? AND idempotency_key=?",(brand,req.idempotency_key)).fetchone()
            if existing:
                if existing["request_hash"]!=digest: fail(409,"idempotency_conflict","Key belongs to a different request.")
                return self.public(existing)
            executable=self.available and req.engine=="claude-cli"
            if executable and db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]>=self.config.max_queued:
                fail(429,"queue_full","Studio generation queue is full.")
            jid=str(uuid.uuid4())
            status="queued" if executable else "blocked"
            reason=None if executable else ("Hybrid GPT routing is pending B3; no provider was invoked." if req.engine=="claude-gpt" else "Claude execution disabled until a trusted isolated launcher and subscription billing are confirmed.")
            at=now()
            db.execute("""INSERT INTO jobs(id,brand,idempotency_key,request_hash,request_json,status,reason,created_at,updated_at,folder,billing_mode)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(jid,brand,req.idempotency_key,digest,stable(request),status,reason,at,at,"job-"+jid,"subscription-confirmed" if executable else None))
            self._event(db,jid,status,{"reason":reason,"executionStarted":False})
            return self.public(self._row(db,brand,jid))
    def get(self,brand,jid):
        with self.store.tx() as db: return self.public(self._row(db,brand,jid))
    def cancel(self,brand,jid):
        with self.store.tx(write=True) as db:
            j=self._row(db,brand,jid); s=j["status"]
            if s in ("blocked","queued"):
                new="cancelled";reason="Cancelled before execution."
            elif s in ("starting","running"):
                new="cancelling";reason="Cancellation requested; waiting for runner termination."
            elif s=="cancelling" or s=="cancelled": return self.public(j)
            else: fail(409,"not_cancellable","This job has finished or is registering its output.")
            db.execute("UPDATE jobs SET status=?,reason=?,updated_at=? WHERE id=?",(new,reason,now(),jid))
            self._event(db,jid,new,{"reason":reason,"executionStarted":bool(j["execution_started"])})
            return self.public(self._row(db,brand,jid))
    def event_stream(self,brand,jid,cursor):
        # Threaded StreamingResponse iterator. Reconnectable cursor; max request duration
        # avoids a permanent synchronous thread. No fake percentage estimates.
        deadline=time.monotonic()+25
        while True:
            with self.store.tx() as db:
                j=self._row(db,brand,jid)
                rows=[dict(r) for r in db.execute("SELECT * FROM job_events WHERE job_id=? AND seq>? ORDER BY seq LIMIT 200",(jid,cursor))]
                state=j["status"]
            for e in rows:
                cursor=e["seq"]
                yield f'id: {cursor}\nevent: {e["event"]}\ndata: {stable({"jobId":jid,"at":e["created_at"],**json.loads(e["payload"])})}\n\n'
            if len(rows)==200: continue
            if state in TERMINAL: return
            if time.monotonic()>=deadline: return
            if not rows: yield ": waiting for worker\n\n"
            time.sleep(.5)
    def claim(self,worker_id):
        if not self.available: return None
        with self.store.tx(write=True) as db:
            # One creative worker process at a time for this constrained server.
            # Uncertain orphan executions block claims until an operator confirms stop.
            if any(x["brand"] in self.store.settings.brands for x in db.execute("SELECT brand FROM jobs WHERE status IN ('starting','running','cancelling','finalizing') OR unknown_execution=1")): return None
            queued=db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at,id").fetchall()
            j=next((x for x in queued if x["brand"] in self.store.settings.brands),None)
            if not j: return None
            db.execute("UPDATE jobs SET status='starting',worker_id=?,heartbeat=?,updated_at=? WHERE id=?",(worker_id,time.time(),now(),j["id"]))
            self._event(db,j["id"],"starting",{"executionStarted":False})
            return dict(self._row(db,j["brand"],j["id"]))
    def permit_start(self,brand,jid,worker_id):
        with self.store.tx(write=True) as db:
            j=self._row(db,brand,jid)
            if j["worker_id"]!=worker_id or j["status"]!="starting": return False
            # Mark intent before Popen. A crash after this point is never automatically retried.
            db.execute("UPDATE jobs SET status='running',execution_started=1,heartbeat=?,updated_at=? WHERE id=?",(time.time(),now(),jid))
            self._event(db,jid,"running",{"executionStarted":True,"phase":"runner_launch"})
            return True
    def heartbeat(self,brand,jid,worker_id):
        with self.store.tx(write=True) as db:
            j=self._row(db,brand,jid)
            if j["worker_id"]!=worker_id or j["status"] not in ACTIVE: return "ownership_lost"
            db.execute("UPDATE jobs SET heartbeat=? WHERE id=?",(time.time(),jid))
            return j["status"]
    def observe(self,brand,jid,worker_id,event,payload,session_id=None,usage=None):
        with self.store.tx(write=True) as db:
            j=self._row(db,brand,jid)
            if j["worker_id"]!=worker_id or j["status"] not in ACTIVE: return False
            if session_id:
                db.execute("UPDATE jobs SET session_id=? WHERE id=?",(session_id,jid))
            if usage is not None:
                db.execute("UPDATE jobs SET usage_json=? WHERE id=?",(stable(usage),jid))
            self._event(db,jid,event,payload)
            return True
    def begin_finalization(self,brand,jid,worker_id):
        with self.store.tx(write=True) as db:
            j=self._row(db,brand,jid)
            if j["worker_id"]!=worker_id or j["status"]!="running": return False
            db.execute("UPDATE jobs SET status='finalizing',heartbeat=?,updated_at=? WHERE id=?",(time.time(),now(),jid))
            self._event(db,jid,"finalizing",{"phase":"validate_generated_artifacts"})
            return True
    def finish(self,brand,jid,worker_id,status,reason=None,exit_code=None,result=None,unknown=False):
        if status not in TERMINAL: raise ValueError("Invalid terminal state.")
        with self.store.tx(write=True) as db:
            j=self._row(db,brand,jid)
            if j["worker_id"]!=worker_id or j["status"] not in ACTIVE: return False
            if status=="done" and (j["status"]!="finalizing" or not result): raise ValueError("Invalid completion.")
            pid=result["id"] if result else None
            rev=result["revision"] if result else None
            db.execute("UPDATE jobs SET status=?,reason=?,exit_code=?,result_project_id=?,result_revision=?,unknown_execution=?,updated_at=? WHERE id=?",
                       (status,reason,exit_code,pid,rev,int(unknown),now(),jid))
            self._event(db,jid,status,{"reason":reason,"projectId":pid,"revision":rev,"exitCode":exit_code,"executionUncertain":unknown})
            return True
    def mark_stale(self,older_than_sec=120):
        """Quarantine lost jobs; never retry paid generation automatically."""
        if older_than_sec<30: raise ValueError("Stale threshold must be >=30 seconds.")
        with self.store.tx(write=True) as db:
            rows=[j for j in db.execute("SELECT * FROM jobs WHERE status IN ('starting','running','cancelling','finalizing') AND heartbeat<?",(time.time()-older_than_sec,)) if j["brand"] in self.store.settings.brands]
            for j in rows:
                db.execute("UPDATE jobs SET status='needs_review',reason=?,unknown_execution=1,updated_at=? WHERE id=?",
                    ("Worker heartbeat lost; verify process/container is stopped before releasing queue.",now(),j["id"]))
                self._event(db,j["id"],"needs_review",{"reason":"worker_heartbeat_lost","executionUncertain":True})
            return [j["id"] for j in rows]
    def acknowledge_stopped(self,jid):
        """Operator-only; caller is responsible for confirming isolation runtime stopped."""
        with self.store.tx(write=True) as db:
            j=db.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
            if not j or j["brand"] not in self.store.settings.brands or j["status"]!="needs_review" or not j["unknown_execution"]: return False
            db.execute("UPDATE jobs SET unknown_execution=0,updated_at=? WHERE id=?",(now(),jid))
            self._event(db,jid,"operator_confirmed_stopped",{"automaticRetry":False})
            return True


    def record_recovered(self,jid,result):
        """Operator reconciliation only after a previously finalized folder was validated."""
        with self.store.tx(write=True) as db:
            j=db.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
            if not j or j["brand"] not in self.store.settings.brands or j["status"]!="needs_review" or j["unknown_execution"] or result["id"]!=j["folder"]:
                fail(409,"recovery_conflict","Job is not eligible for artifact-only recovery.")
            db.execute("UPDATE jobs SET status='done',reason=?,result_project_id=?,result_revision=?,updated_at=? WHERE id=?",
                ("Recovered completed artifacts without invoking provider.",result["id"],result["revision"],now(),jid))
            self._event(db,jid,"recovered",{"projectId":result["id"],"revision":result["revision"],"automaticRetry":False})
            self._event(db,jid,"done",{"projectId":result["id"],"revision":result["revision"],"recovered":True})
            return self.public(db.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone())
