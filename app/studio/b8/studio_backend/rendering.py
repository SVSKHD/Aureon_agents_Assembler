"""B4 vertical slice: deterministic edits of flattened original videos.

Native arbitrary Studio effects require the shared v4 compositor, not an approximation.
No AI calls. Development-only runner, explicitly enabled, one render at a time.
"""
from __future__ import annotations
import math,os,shutil,signal,subprocess,time,uuid
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal
from .core import *

class FrameRange(Strict):
    start:int=Field(ge=0,le=1000000)
    end:int=Field(ge=1,le=1000000)

class FrameEdit(Strict):
    base_revision:int=Field(ge=1)
    segments:list[FrameRange]=Field(min_length=1,max_length=20)

class RenderRequest(Strict):
    revision:int=Field(ge=1)
    profile:Literal["source","720p","1080p"]="source"
    idempotency_key:str=Field(min_length=8,max_length=120)

@dataclass(frozen=True)
class RenderConfig:
    enabled:bool=False
    threads:int=2
    timeout_sec:int=900
    @classmethod
    def from_env(cls):return cls(os.getenv("STUDIO_LOCAL_RENDER_ENABLED")=="1")
    @property
    def available(self):return self.enabled and bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))

DDL="""
CREATE TABLE IF NOT EXISTS render_jobs(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, project_id TEXT NOT NULL, revision INTEGER NOT NULL,
 idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
 plan TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, progress REAL,
 artifact_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(brand,idempotency_key));
CREATE TABLE IF NOT EXISTS render_artifacts(
 id TEXT PRIMARY KEY, brand TEXT NOT NULL, project_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
 relpath TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, metadata TEXT NOT NULL,
 created_at TEXT NOT NULL, UNIQUE(brand,project_id,fingerprint));
CREATE TABLE IF NOT EXISTS render_approval_artifacts(
 approval_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, artifact_id TEXT NOT NULL, sha256 TEXT NOT NULL);
"""

def media_info(path:Path):
    exe=shutil.which("ffprobe")
    if not exe:fail(503,"media_probe_unavailable","FFprobe required.")
    try:
        cmd=[exe,"-v","error","-protocol_whitelist","file,pipe","-show_entries","stream=codec_type,codec_name,width,height,sample_aspect_ratio,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration","-of","json",str(path)]
        r=subprocess.run(cmd,capture_output=True,check=True,timeout=20,env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8"})
        m=json.loads(r.stdout)
        stream=next(s for s in m["streams"] if s["codec_type"]=="video")
        fps=Fraction(stream["avg_frame_rate"])
        if not 1<=fps<=120:raise ValueError()
        n=int(stream["nb_frames"])
        if n<=0:raise ValueError()
        seconds=float(stream.get("duration") or m["format"]["duration"])
        if not math.isfinite(seconds) or seconds<=0:raise ValueError()
        return {"width":stream["width"],"height":stream["height"],"fps":str(fps),"frames":n,"duration":seconds,
                "audio":any(s["codec_type"]=="audio" for s in m["streams"]),"audioCodec":next((s.get("codec_name") for s in m["streams"] if s["codec_type"]=="audio"),None),"codec":stream["codec_name"],"sar":stream.get("sample_aspect_ratio"),
                "constantRateCandidate":Fraction(stream["r_frame_rate"])==fps and abs(seconds-float(Fraction(n,1)/fps))<max(.15,2/float(fps))}
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,StopIteration,ZeroDivisionError):
        fail(422,"unsupported_source","Frame edit requires a probeable video with finite duration and frame count.")

class RenderService:
    def __init__(self,store:Store,cfg:RenderConfig|None=None):
        self.store=store;self.cfg=cfg or RenderConfig.from_env()
        with store.tx(write=True) as db:db.executescript(DDL)
    def brand(self,b):
        if b not in BRANDS or b not in self.store.settings.brands:fail(404,"brand_not_found","Brand unavailable.")
    def src_asset(self,db,p,doc):
        a=db.execute("SELECT * FROM assets WHERE brand=? AND project_id=? AND id=?",(p["brand"],p["id"],doc["originalVideoAssetId"])).fetchone()
        if not a:fail(404,"asset_not_found","Original video is unavailable.")
        return a
    def frame_edit(self,brand,pid,req):
        self.brand(brand)
        with self.store.tx() as db:
            p=self.store.project(db,brand,pid);self.store.require_active(db,brand,pid);r=self.store.revision(db,brand,pid,req.base_revision)
            if p["current_revision"]!=req.base_revision:fail(409,"revision_conflict","Reload latest revision.")
            doc=json.loads(r["doc"])
            if doc["timeline"] is not None:fail(422,"native_compositor_required","Use the native editor for layered projects.")
            a=self.src_asset(db,p,doc);source=self.store.verify_asset(p,a)
        meta=media_info(source)
        if meta["sar"] not in (None,"1:1","N/A"):fail(422,"non_square_pixels","Frame renderer requires square-pixel source.")
        if not meta["constantRateCandidate"]:fail(422,"vfr_not_supported","Frame editing requires constant-rate source. Use native renderer for variable-rate video.")
        fps=Fraction(meta["fps"]);segments=[s.model_dump() for s in req.segments]
        if any(s["start"]>=s["end"] or s["end"]>meta["frames"] for s in segments):fail(422,"invalid_frame_range","A frame range exceeds the source video.")
        if sum(s["end"]-s["start"] for s in segments)/fps>180:fail(422,"render_too_long","Maximum demo output is 180 seconds.")
        is_original=segments==[{"start":0,"end":meta["frames"]}]
        if is_original:doc.pop("frameEdit",None)
        else:doc["frameEdit"]={"sourceSha256":a["sha256"],"fps":meta["fps"],"segments":segments,"sourceFrames":meta["frames"]}
        doc["renderRequired"]=not is_original
        with self.store.tx(write=True) as db:
            p=self.store.project(db,brand,pid)
            self.store.require_active(db,brand,pid)
            if p["current_revision"]!=req.base_revision:fail(409,"revision_conflict","Reload latest revision.")
            r=self.store.revision(db,brand,pid,req.base_revision)
            if r["doc"]==stable(doc):return self.store.public_project(db,p)
            n=req.base_revision+1;h=hash_obj({"doc":doc,"assets":[[a["id"],a["sha256"]] for a in self.store.assets(db,brand,pid)]})
            db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?)",(brand,pid,n,stable(doc),h,now()))
            db.execute("UPDATE projects SET current_revision=? WHERE brand=? AND id=?",(n,brand,pid))
            return self.store.public_project(db,self.store.project(db,brand,pid))
    def artifact_path(self,a):
        path=path_at(self.store.settings.media_root,a["relpath"])
        if path.stat().st_size!=a["bytes"] or file_hash(path)!=a["sha256"]:fail(409,"render_asset_changed","Rendered file is missing or has changed.")
        return path
    def job_public(self,r):
        return {"jobId":r["id"],"projectId":r["project_id"],"revision":r["revision"],"status":r["status"],"reason":r["reason"],"progress":r["progress"],"assetId":r["artifact_id"],
                "url":f"/api/v1/studio/brands/{r['brand']}/render-artifacts/{r['artifact_id']}" if r["artifact_id"] else None}
    def plan(self,brand,pid):
        self.brand(brand)
        with self.store.tx() as db:
            self.store.require_active(db,brand,pid)
            p=self.store.public_project(db,self.store.project(db,brand,pid))
            return {"revision":p["revision"],"action":"reuse_original" if not p["renderRequired"] else "render_required",
                    "videoAssetId":p["originalVideoAssetId"] if not p["renderRequired"] else None,
                    "workerAvailable":self.cfg.available,"nativeRendererAvailable":False,
                    "mode":"frame-edit" if p.get("frameEdit") else "native" if p["renderRequired"] else "original",
                    "reason":"Native compositor not connected." if p["renderRequired"] and not p.get("frameEdit") else "Original unchanged or deterministic frame-edit plan."}
    def submit(self,brand,pid,req):
        self.brand(brand)
        with self.store.tx(write=True) as db:
            p=self.store.project(db,brand,pid)
            self.store.require_active(db,brand,pid)
            if req.revision!=p["current_revision"]:fail(409,"revision_conflict","Render current revision.")
            doc=json.loads(self.store.revision(db,brand,pid,req.revision)["doc"])
            if not doc["renderRequired"]:return {"status":"reuse_original","revision":req.revision,"assetId":doc["originalVideoAssetId"],"jobId":None}
            if not doc.get("frameEdit") or doc.get("timeline") is not None:fail(503,"native_compositor_required","Exact native compositor adapter required for non-frame edits.")
            plan={"frameEdit":doc["frameEdit"],"profile":req.profile,"sourceAssetId":doc["originalVideoAssetId"],"renderer":"ffmpeg-cfr-v1"}
            fingerprint=hash_obj(plan);request_hash=hash_obj({"project":pid,"revision":req.revision,"plan":plan})
            old=db.execute("SELECT * FROM render_jobs WHERE brand=? AND idempotency_key=?",(brand,req.idempotency_key)).fetchone()
            if old:
                if old["request_hash"]!=request_hash:fail(409,"idempotency_conflict","Render key already used.")
                return self.job_public(old)
            cached=db.execute("SELECT * FROM render_artifacts WHERE brand=? AND project_id=? AND fingerprint=?",(brand,pid,fingerprint)).fetchone()
            if cached:self.artifact_path(cached)
            status="done" if cached else ("queued" if self.cfg.available else "blocked")
            at=now();jid=str(uuid.uuid4())
            db.execute("INSERT INTO render_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (jid,brand,pid,req.revision,req.idempotency_key,request_hash,fingerprint,stable(plan),status,None if status!="blocked" else "Local render worker disabled.",1.0 if cached else None,cached["id"] if cached else None,at,at))
            return self.job_public(db.execute("SELECT * FROM render_jobs WHERE id=?",(jid,)).fetchone())
    def get(self,brand,jid):
        self.brand(brand)
        with self.store.tx() as db:
            r=db.execute("SELECT * FROM render_jobs WHERE brand=? AND id=?",(brand,jid)).fetchone()
            if not r:fail(404,"render_not_found","Render job unavailable.")
            return self.job_public(r)
    def cancel(self,brand,jid):
        self.brand(brand)
        with self.store.tx(write=True) as db:
            r=db.execute("SELECT * FROM render_jobs WHERE brand=? AND id=?",(brand,jid)).fetchone()
            if not r:fail(404,"render_not_found","Render job unavailable.")
            if r["status"] in ("queued","blocked"):s="cancelled"
            elif r["status"]=="running":s="cancelling"
            elif r["status"] in ("cancelling","cancelled"):return self.job_public(r)
            else:fail(409,"not_cancellable","Render already terminal.")
            db.execute("UPDATE render_jobs SET status=?,updated_at=? WHERE id=?",(s,now(),jid))
            return self.job_public(db.execute("SELECT * FROM render_jobs WHERE id=?",(jid,)).fetchone())
    def claim(self):
        if not self.cfg.available:return None
        with self.store.tx(write=True) as db:
            if any(x["brand"] in self.store.settings.brands for x in db.execute("SELECT brand FROM render_jobs WHERE status IN ('running','cancelling')")):return None
            rows=db.execute("SELECT * FROM render_jobs WHERE status='queued' ORDER BY created_at,id").fetchall()
            r=next((x for x in rows if x["brand"] in self.store.settings.brands),None)
            if not r:return None
            cached=db.execute("SELECT * FROM render_artifacts WHERE brand=? AND project_id=? AND fingerprint=?",(r["brand"],r["project_id"],r["fingerprint"])).fetchone()
            if cached:
                self.artifact_path(cached)
                db.execute("UPDATE render_jobs SET status='done',artifact_id=?,progress=1,updated_at=? WHERE id=?",(cached["id"],now(),r["id"]))
                return None
            db.execute("UPDATE render_jobs SET status='running',progress=0,updated_at=? WHERE id=?",(now(),r["id"]))
            return dict(r)
    def progress(self,jid,progress):
        with self.store.tx(write=True) as db:
            r=db.execute("SELECT status,progress FROM render_jobs WHERE id=?",(jid,)).fetchone()
            if r["status"]=="running":db.execute("UPDATE render_jobs SET progress=?,updated_at=? WHERE id=?",(max(r["progress"] or 0,min(.99,progress)),now(),jid))
            return r["status"]
    def finish(self,jid,status,reason=None,artifact=None):
        with self.store.tx(write=True) as db:
            r=db.execute("SELECT * FROM render_jobs WHERE id=?",(jid,)).fetchone()
            if r["status"]=="cancelling":status="cancelled";artifact=None
            if r["status"] not in ("running","cancelling"):return
            aid=None
            if status=="done" and artifact:
                aid=artifact["id"]
                db.execute("INSERT INTO render_artifacts VALUES(?,?,?,?,?,?,?,?,?)",(aid,r["brand"],r["project_id"],r["fingerprint"],artifact["relpath"],artifact["sha256"],artifact["bytes"],stable(artifact["metadata"]),now()))
            db.execute("UPDATE render_jobs SET status=?,reason=?,progress=?,artifact_id=?,updated_at=? WHERE id=?",(status,reason,1.0 if status=="done" else r["progress"],aid,now(),jid))
    def approval_artifact(self,db,brand,pid,revision,job_id):
        if not job_id:fail(409,"render_required","Select a verified export for this revision.")
        j=db.execute("SELECT * FROM render_jobs WHERE brand=? AND project_id=? AND id=? AND revision=? AND status='done'",(brand,pid,job_id,revision)).fetchone()
        if not j or not j["artifact_id"]:fail(409,"render_required","Selected render isn't complete for this exact revision.")
        a=db.execute("SELECT * FROM render_artifacts WHERE brand=? AND project_id=? AND id=?",(brand,pid,j["artifact_id"])).fetchone()
        if not a:fail(409,"render_required","Rendered artifact missing.")
        self.artifact_path(a)
        return a

class RenderWorker:
    def __init__(self,service:RenderService):self.s=service
    def run_once(self):
        s=self.s;j=s.claim()
        if not j:return False
        p=None;out=None
        try:
            plan=json.loads(j["plan"]);edit=plan["frameEdit"];fps=Fraction(edit["fps"])
            with s.store.tx() as db:
                project=s.store.project(db,j["brand"],j["project_id"])
                rev=s.store.revision(db,j["brand"],j["project_id"],j["revision"])
                doc=json.loads(rev["doc"]);a=s.src_asset(db,project,doc)
                src=s.store.verify_asset(project,a)
                if a["sha256"]!=edit["sourceSha256"]:raise ValueError("source_changed")
            meta=media_info(src);audio=meta["audio"]
            n=len(edit["segments"]);duration=sum(x["end"]-x["start"] for x in edit["segments"])/fps
            chain=[];concat=[]
            for i,t in enumerate(edit["segments"]):
                # Frame ranges are end-exclusive; audio follows source times.
                chain.append(f"[0:v:0]trim=start_frame={t['start']}:end_frame={t['end']},setpts=PTS-STARTPTS[v{i}]")
                concat.append(f"[v{i}]")
                if audio:
                    st=float(Fraction(t["start"],1)/fps);en=float(Fraction(t["end"],1)/fps);d=en-st
                    chain.append(f"[0:a:0]atrim=start={st:.9f}:end={en:.9f},asetpts=PTS-STARTPTS,apad,atrim=duration={d:.9f}[a{i}]")
                    concat.append(f"[a{i}]")
            chain.append("".join(concat)+f"concat=n={n}:v=1:a={int(audio)}[vcat]"+("[aout]" if audio else ""))
            if plan["profile"]=="source":vf="pad=ceil(iw/2)*2:ceil(ih/2)*2"
            else:
                w,h=(720,1280) if plan["profile"]=="720p" else (1080,1920)
                vf=f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
            chain.append(f"[vcat]{vf},setsar=1[vout]")
            root=s.store.settings.media_root
            for part in (".studio-renders",j["brand"],j["id"]):
                (root/part).mkdir(mode=0o700,exist_ok=True);root=path_at(root,part,directory=True)
            out=root/"render.mp4"
            if out.exists():raise ValueError("output_exists")
            logfile=root/"progress.txt"
            cmd=[shutil.which("ffmpeg"),"-v","error","-nostdin","-n","-protocol_whitelist","file,pipe","-i",str(src),"-filter_complex_threads","1","-filter_complex",";".join(chain),"-map","[vout]"]
            if audio:cmd+=["-map","[aout]","-c:a","aac","-b:a","160k"]
            cmd+=["-c:v","libx264","-threads",str(s.cfg.threads),"-preset","fast","-crf","18","-pix_fmt","yuv420p","-r",str(fps),"-fps_mode","cfr","-movflags","+faststart","-progress",str(logfile),"-nostats",str(out)]
            p=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            deadline=time.monotonic()+s.cfg.timeout_sec
            while p.poll() is None:
                if time.monotonic()>deadline:raise TimeoutError("render_timeout")
                pct=0.0
                if logfile.exists():
                    values=re.findall(r"^out_time_us=(\d+)$",logfile.read_text(errors="replace"),re.M)
                    if values:pct=int(values[-1])/1e6/float(duration)
                if s.progress(j["id"],pct)=="cancelling":raise InterruptedError("render_cancelled")
                time.sleep(.2)
            if p.returncode!=0:raise RuntimeError("ffmpeg_failed")
            result=media_info(out)
            expected=sum(x["end"]-x["start"] for x in edit["segments"])
            if result["codec"]!="h264" or result["frames"]!=expected or result["audio"]!=audio or (audio and result["audioCodec"]!="aac"):raise ValueError("render_validation_failed")
            if file_hash(src)!=edit["sourceSha256"]:raise ValueError("source_changed_during_render")
            artifact={"id":"render-"+str(uuid.uuid4()),"relpath":out.relative_to(s.store.settings.media_root).as_posix(),"sha256":file_hash(out),"bytes":out.stat().st_size,"metadata":result}
            s.finish(j["id"],"done",artifact=artifact)
        except Exception:
            if p and p.poll() is None:
                try:os.killpg(p.pid,signal.SIGTERM);p.wait(timeout=3)
                except subprocess.TimeoutExpired:os.killpg(p.pid,signal.SIGKILL);p.wait(timeout=5)
                except ProcessLookupError:pass
            s.finish(j["id"],"failed","Render failed, timed out or was cancelled. Partial artifacts retained; no change to original.")
        return True
