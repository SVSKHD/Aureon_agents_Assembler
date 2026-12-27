"""B6: normalized platform observations and deterministic weekly reports."""
from __future__ import annotations
from datetime import datetime,timezone,timedelta
from zoneinfo import ZoneInfo
from dataclasses import dataclass
from .core import *
from .publishing import PublishConfig,utc_at
import httpx,math,uuid

COUNTS=("views","reach","likes","comments","saves","shares","followers_gained")
# Unique reach is a per-post metric, not unique people across the brand.
MEASURES=("average_watch_seconds","completion_rate")
class Metrics(Strict):
    views:int|None=Field(None,ge=0,strict=True)
    reach:int|None=Field(None,ge=0,strict=True)
    likes:int|None=Field(None,ge=0,strict=True)
    comments:int|None=Field(None,ge=0,strict=True)
    saves:int|None=Field(None,ge=0,strict=True)
    shares:int|None=Field(None,ge=0,strict=True)
    followers_gained:int|None=Field(None,ge=0,strict=True)
    average_watch_seconds:float|None=Field(None,ge=0,allow_inf_nan=False)
    completion_rate:float|None=Field(None,ge=0,le=1,allow_inf_nan=False)
class Observation(Strict):
    platform:Literal["instagram","youtube","threads"]
    accountRef:str=Field(pattern=IDENT)
    postId:str=Field(pattern=IDENT)
    observedAt:datetime
    metrics:Metrics
class ReportRequest(Strict):
    start:datetime
    end:datetime
DDL="""
CREATE TABLE IF NOT EXISTS analytics_snapshots(
 id TEXT PRIMARY KEY,brand TEXT NOT NULL,target_id TEXT NOT NULL,observed_at TEXT NOT NULL,
 observed_epoch REAL NOT NULL,metrics TEXT NOT NULL,created_at TEXT NOT NULL,
 UNIQUE(target_id,observed_epoch));
CREATE TABLE IF NOT EXISTS analytics_reports(
 id TEXT PRIMARY KEY,brand TEXT NOT NULL,start_at TEXT NOT NULL,end_at TEXT NOT NULL,
 fingerprint TEXT NOT NULL,result TEXT NOT NULL,created_at TEXT NOT NULL,
 UNIQUE(brand,fingerprint));
"""
@dataclass(frozen=True)
class AnalyticsConfig(PublishConfig):
    @classmethod
    def from_env(cls):
        return cls(os.getenv("STUDIO_ANALYTICS_BRIDGE_URL",""),os.getenv("STUDIO_ANALYTICS_BRIDGE_TOKEN",""),
                   os.getenv("STUDIO_ANALYTICS_ENABLED")=="1",os.getenv("STUDIO_ANALYTICS_BRIDGE_CONFIRMED")=="1",60)
class Analytics:
    def __init__(self,store,publishing,cfg=None):
        self.store=store;self.p=publishing;self.cfg=cfg or AnalyticsConfig.from_env()
        with store.tx(write=True) as db:db.executescript(DDL)
    def record(self,brand,tid,obs:Observation):
        """Trusted bridge/worker only: no frontend metrics ingestion endpoint."""
        self.p.brand(brand);observed=utc_at(obs.observedAt);metrics=obs.metrics.model_dump()
        if observed.timestamp()>datetime.now(timezone.utc).timestamp()+300:fail(422,"future_observation","Observation is in the future.")
        with self.store.tx(write=True) as db:
            t=self.p._target(db,brand,tid)
            if t["status"]!="published" or not t["verified_at"] or (t["platform"],t["account_ref"],t["post_id"])!=(obs.platform,obs.accountRef,obs.postId):
                fail(409,"unverified_post","Observation must match the verified destination.")
            if observed<datetime.fromisoformat(t["published_at"]):fail(422,"invalid_observation","Observation predates publication.")
            old=db.execute("SELECT * FROM analytics_snapshots WHERE target_id=? AND observed_epoch=?",(tid,observed.timestamp())).fetchone()
            if old:
                if old["metrics"]!=stable(metrics):fail(409,"observation_conflict","Existing observation is immutable.")
                return old["id"]
            sid=str(uuid.uuid4())
            db.execute("INSERT INTO analytics_snapshots VALUES(?,?,?,?,?,?,?)",(sid,brand,tid,observed.isoformat(),observed.timestamp(),stable(metrics),now()))
            return sid
    def snapshots(self,brand,tid):
        self.p.brand(brand)
        with self.store.tx() as db:
            self.p._target(db,brand,tid)
            return {"snapshots":[{"id":s["id"],"observedAt":s["observed_at"],"metrics":json.loads(s["metrics"])} for s in db.execute("SELECT * FROM analytics_snapshots WHERE brand=? AND target_id=? ORDER BY observed_epoch DESC LIMIT 500",(brand,tid))]}
    def due(self,limit=20):
        if not self.cfg.available:return []
        cut=datetime.now(timezone.utc).timestamp()-6*3600
        with self.store.tx() as db:
            return [dict(t) for t in db.execute("""SELECT t.* FROM publication_targets t JOIN social_accounts a ON
                a.brand=t.brand AND a.id=t.account_id AND a.account_ref=t.account_ref AND a.connected=1
                WHERE t.status='published' AND t.verified_at IS NOT NULL
                AND NOT EXISTS(SELECT 1 FROM analytics_snapshots s WHERE s.target_id=t.id AND s.observed_epoch>=?)
                ORDER BY COALESCE((SELECT MAX(s.observed_epoch) FROM analytics_snapshots s WHERE s.target_id=t.id),0),t.verified_at""",(cut,)).fetchall() if t["brand"] in self.store.settings.brands][:limit]
    def report(self,brand,req:ReportRequest):
        self.p.brand(brand);start=utc_at(req.start);end=utc_at(req.end)
        if end<=start or end-start>timedelta(days=31) or end>datetime.now(timezone.utc):
            fail(422,"invalid_report_window","Use a completed, positive window of at most 31 days.")
        with self.store.tx(write=True) as db:
            rows=[];platforms={};inputs=[]
            for t in db.execute("""SELECT t.*, b.project_id FROM publication_targets t
              JOIN publication_batches b ON b.id=t.batch_id WHERE t.brand=? AND t.status='published' AND t.verified_at IS NOT NULL ORDER BY t.id""",(brand,)):
                pub=datetime.fromisoformat(t["published_at"])
                if pub>=end:continue
                def latest(when):
                    return db.execute("SELECT * FROM analytics_snapshots WHERE target_id=? AND observed_epoch<=? ORDER BY observed_epoch DESC LIMIT 1",(t["id"],when.timestamp())).fetchone()
                base=latest(start);cur=latest(end);is_new=start<=pub<end
                # If no observation inside the window, do not pretend unchanged counts are zero.
                inside=bool(cur and cur["observed_epoch"]>start.timestamp())
                b=json.loads(base["metrics"]) if base else {}
                c=json.loads(cur["metrics"]) if inside else {}
                deltas={k:(c[k]-(b[k] if b.get(k) is not None else 0)) if c.get(k) is not None and (b.get(k) is not None or (is_new and base is None)) else None for k in COUNTS}
                # reach reflects per-post change, not de-duplicated audience. Metrics possibly revised by platform.
                row={"targetId":t["id"],"projectId":t["project_id"],"platform":t["platform"],"accountId":t["account_id"],"postId":t["post_id"],"postUrl":t["post_url"],"publishedAt":t["published_at"],
                     "publishedInWindow":is_new,"baselineAt":base["observed_at"] if base else None,"observedAt":cur["observed_at"] if cur else None,"observationInWindow":inside,
                     "deltas":deltas,"latestMeasures":{k:c.get(k) for k in MEASURES},"negativeCorrection":any(v is not None and v<0 for v in deltas.values())}
                rows.append(row);inputs.append([t["id"],base["id"] if base else None,cur["id"] if cur else None, t["post_id"]])
            # Report explicitly distinguishes known subtotal and missing coverage.
            def aggregate(rs):
                return {"posts":len(rs),"newPosts":sum(r["publishedInWindow"] for r in rs),
                        "observedPosts":sum(r["observationInWindow"] for r in rs),
                        "metrics":{k:{"knownSubtotal":sum(vs) if vs else None,"knownPosts":len(vs),"unknownPosts":len(rs)-len(vs)} for k in COUNTS for vs in [[r["deltas"][k] for r in rs if r["deltas"][k] is not None]]}}
            for platform in sorted({r["platform"] for r in rows}):
                platforms[platform]=aggregate([r for r in rows if r["platform"]==platform])
            ranked=sorted([r for r in rows if r["deltas"]["views"] is not None],key=lambda r:r["deltas"]["views"],reverse=True)
            result={"brandId":brand,"start":start.isoformat(),"end":end.isoformat(),"timezone":"Asia/Kolkata","method":"observed cumulative counter change; null is unavailable; known subtotals are not complete totals","summary":aggregate(rows),"platforms":platforms,"posts":rows,
                    "topByObservedViews":[{"targetId":r["targetId"],"projectId":r["projectId"],"viewsDelta":r["deltas"]["views"]} for r in ranked[:5]],
                    "caveats":["Platform definitions vary; cross-platform totals are known subtotals, not unique people.","Observation timestamps may not align to weekly boundaries. Watch/completion are latest measurements, not weekly averages.","No AI or inferred metrics. Negative changes can be provider corrections."]}
            fingerprint=hash_obj({"algorithm":1,"window":[result["start"],result["end"]],"inputs":inputs})
            old=db.execute("SELECT id,result,created_at FROM analytics_reports WHERE brand=? AND fingerprint=?",(brand,fingerprint)).fetchone()
            if old:return {"reportId":old["id"],"createdAt":old["created_at"],**json.loads(old["result"])}
            rid=str(uuid.uuid4());at=now()
            db.execute("INSERT INTO analytics_reports VALUES(?,?,?,?,?,?,?)",(rid,brand,result["start"],result["end"],fingerprint,stable(result),at))
            return {"reportId":rid,"createdAt":at,**result}
    def reports(self,brand):
        self.p.brand(brand)
        with self.store.tx() as db:return {"reports":[{"reportId":r["id"],"createdAt":r["created_at"],"start":r["start_at"],"end":r["end_at"]} for r in db.execute("SELECT * FROM analytics_reports WHERE brand=? ORDER BY created_at DESC LIMIT 100",(brand,))]}
    def get_report(self,brand,rid):
        self.p.brand(brand)
        with self.store.tx() as db:
            r=db.execute("SELECT * FROM analytics_reports WHERE brand=? AND id=?",(brand,rid)).fetchone()
            if not r:fail(404,"report_not_found","Report unavailable.")
            return {"reportId":rid,"createdAt":r["created_at"],**json.loads(r["result"])}
    def last_week(self,brand,clock=None):
        local=(clock or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Kolkata"))
        end=(local-timedelta(days=local.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
        return self.report(brand,ReportRequest(start=end-timedelta(days=7),end=end))
class AnalyticsWorker:
    def __init__(self,s,transport=None):self.s=s;self.transport=transport
    def run_once(self):
        s=self.s;processed=failed=0
        for t in s.due():
            try:
                with httpx.Client(timeout=s.cfg.timeout,follow_redirects=False,trust_env=False,transport=self.transport) as client:
                    with client.stream("POST",s.cfg.url,headers={"Authorization":"Bearer "+s.cfg.token},json={"platform":t["platform"],"accountRef":t["account_ref"],"postId":t["post_id"]}) as r:
                        r.raise_for_status();b=b""
                        for chunk in r.iter_bytes():
                            b+=chunk
                            if len(b)>256*1024:raise ValueError("response too large")
                s.record(t["brand"],t["id"],Observation.model_validate_json(b));processed+=1
            except Exception:failed+=1
        return {"recorded":processed,"failed":failed}
