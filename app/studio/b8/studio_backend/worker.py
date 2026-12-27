"""Controlled worker for a trusted, operator-provided isolation launcher.

No user-supplied executable or shell command. The launcher must enforce OS isolation,
subscription auth, resource limits and kill all descendants before it exits.
"""
from __future__ import annotations
import argparse, json, math, os, selectors, shutil, signal, subprocess, time, uuid
from pathlib import Path
from fastapi import HTTPException
from .core import *
from .gateway import Gateway, RunnerConfig
from .importer import inspect_folder, import_folder

MAX_LINE=1024*1024
MAX_EVENTS=2000
FORBIDDEN_NAMES={".env",".claude","credentials.json","auth.json","id_rsa","id_ed25519","secrets.json"}

def mkdir_safe(root:Path,name:str):
    dest=root/name
    dest.mkdir(mode=0o700,exist_ok=True)
    return path_at(root,name,directory=True)

def validate_tree(output:Path,manifest:Manifest):
    allowed={a.path for a in manifest.assets}|{"manifest.json"}
    if manifest.native_project: allowed.add(manifest.native_project)
    count=0
    for root,dirs,files in os.walk(output,followlinks=False):
        for name in dirs+files:
            count+=1
            if count>5000:
                fail(422,"artifact_tree_too_large","Too many paths in output.")
            p=Path(root)/name
            if p.is_symlink() or name.startswith(".") or name.lower() in FORBIDDEN_NAMES:
                fail(422,"unsafe_artifact_tree","Output contains a symlink or potentially private hidden artifact.")
            if p.is_file():
                if p.relative_to(output).as_posix() not in allowed or p.stat().st_nlink!=1:
                    fail(422,"unregistered_artifact","All final artifacts must be registered in the manifest and be regular files, not hard links.")
            elif not p.is_dir():
                fail(422,"unsafe_artifact_tree","Output contains an unsupported special file.")

def media_probe(path:Path, require_duration:bool):
    probe=shutil.which("ffprobe")
    if not probe: fail(503,"media_probe_unavailable","ffprobe is required to validate generated media.")
    try:
        p=subprocess.run([probe,"-v","error","-protocol_whitelist","file,pipe","-show_entries","format=duration:stream=codec_type,width,height","-of","json",str(path)],capture_output=True,timeout=15,check=True,env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8"})
        data=json.loads(p.stdout)
        if not any(s.get("codec_type")=="video" and s.get("width",0)>0 and s.get("height",0)>0 for s in data.get("streams",[])):
            raise ValueError("No video/image stream")
        if require_duration:
            duration=float(data["format"]["duration"])
            if not math.isfinite(duration) or duration<=0: raise ValueError("Invalid duration")
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError):
        fail(422,"invalid_media","Generated video or cover did not pass media probing.")

def check_deliverables(output:Path,brand,pid,outputs):
    manifest_path=path_at(output,"manifest.json")
    if manifest_path.stat().st_nlink!=1: fail(422,"unsafe_artifact_tree","Manifest cannot be a hard link.")
    manifest=Manifest.model_validate(read_json(manifest_path))
    validate_tree(output,manifest)
    manifest,assets,doc,_,_=inspect_folder(output,brand,pid)
    roles={a["role"] for a in assets}
    missing=[]
    for expected,role in (("cover","cover"),("audio","narration"),("scenes","scene")):
        if expected in outputs and role not in roles: missing.append(expected)
    if "caption" in outputs and not doc["caption"].strip(): missing.append("caption")
    if "native_project" in outputs and doc["timeline"] is None: missing.append("native_project")
    if missing: fail(422,"missing_deliverable","Generated manifest omits requested deliverables: "+", ".join(missing))
    for a in assets:
        if a["role"] in ("original_video","cover"):
            media_probe(path_at(output,a["path"]),a["role"]=="original_video")
    return manifest

def session_from(obj):
    s=obj.get("session_id")
    return s if isinstance(s,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}",s) else None

def track_event(obj):
    """Persist only safe event metadata; not assistant text, prompts, tool arguments or stderr."""
    if not isinstance(obj,dict): return None
    kind=obj.get("type")
    session=session_from(obj)
    if kind=="system" and obj.get("subtype")=="init":
        return ("provider_session",{"phase":"session_started"},session,None,None)
    if kind in ("assistant","user","tool_use","tool_result","stream_event"):
        # Only metadata; an assistant message alone is not a claim of finished media.
        return ("provider_activity",{"eventType":kind},session,None,None)
    if kind=="result":
        u=obj.get("usage")
        usage={}
        if isinstance(u,dict):
            for k in ("input_tokens","output_tokens","cache_creation_input_tokens","cache_read_input_tokens"):
                n=u.get(k)
                if type(n)==int and 0<=n<=10**12: usage[k]=n
        cost=obj.get("total_cost_usd")
        if type(cost) in (int,float) and math.isfinite(cost) and 0<=cost<=10**6:
            usage["providerEstimatedCostUsd"]=cost
        ok=obj.get("is_error") is False and obj.get("subtype")=="success"
        return ("provider_result",{"success":ok},session,usage,ok)
    return None

def stop_process(proc):
    """Signal the process group. Isolation launcher must also stop containers/descendants."""
    try:
        os.killpg(proc.pid,signal.SIGTERM)
    except ProcessLookupError: pass
    try: proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try: os.killpg(proc.pid,signal.SIGKILL)
        except ProcessLookupError: pass
        proc.wait(timeout=5)

class Worker:
    def __init__(self,gateway:Gateway):
        self.gateway=gateway
        self.worker_id=str(uuid.uuid4())
    def run_once(self):
        g=self.gateway
        j=g.claim(self.worker_id)
        if not j: return False
        brand,jid,folder=j["brand"],j["id"],j["folder"]
        pid=folder
        proc=None
        exit_code=None
        phase="preflight"
        confirmed_exit=False
        def finish(status,reason=None,result=None,unknown=False):
            return g.finish(brand,jid,self.worker_id,status,reason,exit_code,result,unknown)
        try:
            if not shutil.which("ffprobe"):
                finish("failed","ffprobe unavailable; provider was not invoked.")
                return True
            root=g.store.settings.media_root
            stage_root=mkdir_safe(root,".studio-staging")
            stage=stage_root/jid
            stage.mkdir(mode=0o700,exist_ok=False)
            output=stage/"output"
            output.mkdir(mode=0o700)
            request=json.loads(j["request_json"])
            spec={"version":1,"jobId":jid,"brandId":brand,"projectId":pid,"topic":request["topic"],
                  "durationSeconds":request["duration_seconds"],"engine":request["engine"],"outputs":request["outputs"],
                  "billingMode":"subscription-confirmed"}
            reqfile=stage/"request.json"
            reqfile.write_text(stable(spec)); reqfile.chmod(0o600)
            # Recheck the operator gate before creating a process.
            if not g.available:
                finish("failed","Runner configuration became unavailable before launch.")
                return True
            if not g.permit_start(brand,jid,self.worker_id):
                finish("cancelled","Cancelled before launcher start.")
                return True
            phase="execution"
            # Only the trusted launcher path is executable; the request is a file, not executable arguments or shell.
            # Strip inherited credentials including ANTHROPIC_API_KEY and all proxy/secret environment variables.
            proc=subprocess.Popen([str(g.config.launcher),"--request-file",str(reqfile.resolve()),"--output-dir",str(output.resolve())],
                                  cwd=stage,env={"PATH":"/usr/local/bin:/usr/bin:/bin","LANG":"C.UTF-8","HOME":str(stage)},
                                  stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
            deadline=time.monotonic()+g.config.timeout_sec
            last=0.0
            events=0
            seen_result=None
            buffer=b""
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout,selectors.EVENT_READ,"stdout")
                sel.register(proc.stderr,selectors.EVENT_READ,"stderr")
                while sel.get_map() or proc.poll() is None:
                    t=time.monotonic()
                    if t>=deadline:
                        stop_process(proc); confirmed_exit=True;exit_code=proc.returncode
                        finish("needs_review","Runner timed out; process group terminated. No automatic retry.")
                        return True
                    if t-last>=.5:
                        state=g.heartbeat(brand,jid,self.worker_id);last=t
                        if state in ("cancelling","ownership_lost"):
                            stop_process(proc);confirmed_exit=True;exit_code=proc.returncode
                            if state=="cancelling": finish("cancelled","Runner stopped after cancellation.")
                            return True
                    for key,_ in sel.select(.2):
                        data=os.read(key.fileobj.fileno(),65536)
                        if not data:
                            sel.unregister(key.fileobj)
                            continue
                        if key.data=="stderr": continue  # drain, never persist unredacted stderr
                        buffer+=data
                        if len(buffer)>MAX_LINE and b"\n" not in buffer:
                            raise RuntimeError("oversized_event")
                        while b"\n" in buffer:
                            raw,buffer=buffer.split(b"\n",1)
                            if len(raw)>MAX_LINE: raise RuntimeError("oversized_event")
                            try: obj=json.loads(raw)
                            except (ValueError,UnicodeError): continue
                            e=track_event(obj)
                            if not e: continue
                            kind,payload,session,usage,result=e
                            if result is not None: seen_result=result if seen_result is None else seen_result and result
                            # Critical init/result never dropped if long runs hit activity cap.
                            if kind!="provider_activity" or events<MAX_EVENTS:
                                g.observe(brand,jid,self.worker_id,kind,payload,session,usage)
                            events+=1
                    if proc.poll() is not None and not sel.get_map(): break
                # Protocol mandates newline-delimited JSON.
                if buffer.strip(): raise RuntimeError("unterminated_event")
            exit_code=proc.wait(timeout=5);confirmed_exit=True
            if g.heartbeat(brand,jid,self.worker_id)=="cancelling":
                finish("cancelled","Cancelled before artifact registration.")
                return True
            if exit_code!=0 or seen_result is not True:
                finish("needs_review","Provider failed or did not return a successful terminal result; output retained for review, no automatic retry.")
                return True
            if not g.begin_finalization(brand,jid,self.worker_id):
                finish("cancelled","Cancelled before artifact registration.")
                return True
            phase="finalization"
            output=path_at(root,".studio-staging/"+jid+"/output",directory=True)
            check_deliverables(output,brand,pid,request["outputs"])
            # The isolation launcher contract requires all children to be stopped and the output sealed
            # at successful exit. Rename within the same media root; no multi-GB duplication.
            brand_root=mkdir_safe(root,brand)
            final=brand_root/folder
            if final.exists() or final.is_symlink(): fail(409,"output_conflict","Reserved output folder already exists.")
            output.rename(final)
            # DB import is idempotent. A crash here retains the completed folder for operator reconciliation.
            registered=import_folder(g.store,brand,folder,expected_project_id=pid)
            finish("done",result=registered["project"])
            return True
        except HTTPException as ex:
            # Only internal error code, not raw tool output or generated text.
            code=ex.detail.get("code","validation_failed") if isinstance(ex.detail,dict) else "validation_failed"
            if proc is not None and not confirmed_exit:
                try: stop_process(proc); confirmed_exit=True;exit_code=proc.returncode
                except Exception: pass
            finish("needs_review" if phase!="preflight" else "failed",f"Studio validation failed: {code}. Output retained; no auto retry.",unknown=proc is not None and not confirmed_exit)
            return True
        except Exception:
            if proc is not None and not confirmed_exit:
                try: stop_process(proc);confirmed_exit=True;exit_code=proc.returncode
                except Exception: pass
            finish("needs_review" if phase!="preflight" else "failed","Runner or registration failure; inspect isolated workspace. No automatic retry.",unknown=proc is not None and not confirmed_exit)
            return True
        finally:
            if proc:
                for f in (proc.stdout,proc.stderr):
                    if f: f.close()

def reconcile_completed_folder(gateway:Gateway,jid:str):
    """Never rerun Claude. Reconcile only the reserved final folder after operator review."""
    with gateway.store.tx() as db:
        j=db.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
        if not j or j["status"]!="needs_review" or j["unknown_execution"]:
            fail(409,"recovery_conflict","Confirm the isolation runtime is stopped before recovery.")
        j=dict(j)
    if j["brand"] not in gateway.store.settings.brands:
        fail(404,"brand_not_found","Brand unavailable.")
    folder=j["folder"]
    final=path_at(gateway.store.settings.media_root,j["brand"]+"/"+folder,directory=True)
    check_deliverables(final,j["brand"],folder,json.loads(j["request_json"])["outputs"])
    result=import_folder(gateway.store,j["brand"],folder,expected_project_id=folder)
    return gateway.record_recovered(jid,result["project"])

def main():
    parser=argparse.ArgumentParser(description="Studio B2 development worker. No production deployment.")
    parser.add_argument("--once",action="store_true")
    parser.add_argument("--mark-stale",type=int,metavar="SECONDS")
    parser.add_argument("--acknowledge-stopped",metavar="JOB_ID")
    parser.add_argument("--reconcile-completed-folder",metavar="JOB_ID")
    parser.add_argument("--confirm-isolated-process-stopped",action="store_true")
    args=parser.parse_args()
    gateway=Gateway(Store(Settings.from_env()),RunnerConfig.from_env())
    if args.mark_stale:
        print(json.dumps({"quarantined":gateway.mark_stale(args.mark_stale)}));return
    if args.acknowledge_stopped:
        if not args.confirm_isolated_process_stopped: parser.error("confirm the entire isolation runtime was stopped before releasing the queue")
        print(json.dumps({"released":gateway.acknowledge_stopped(args.acknowledge_stopped)}));return
    if args.reconcile_completed_folder:
        if not args.confirm_isolated_process_stopped: parser.error("confirm the entire isolation runtime was stopped before recovery")
        print(json.dumps(reconcile_completed_folder(gateway,args.reconcile_completed_folder)));return
    if not gateway.available: parser.error("Runner disabled. Configure and verify the trusted isolated launcher and billing mode first.")
    worker=Worker(gateway)
    if args.once: worker.run_once();return
    while True:
        if not worker.run_once(): time.sleep(1)
if __name__=="__main__":main()
