import json, os, shutil, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from fastapi.testclient import TestClient
from app.studio.b8.studio_backend.app import create_app
from app.studio.b8.studio_backend.core import Settings
from app.studio.b8.studio_backend.gateway import RunnerConfig, Gateway
from app.studio.b8.studio_backend.worker import Worker, reconcile_completed_folder
from app.studio.b8.studio_backend.claude_adapter import check_auth

TOKEN="test-secret-very-long-for-dev-only"
BR="/api/v1/studio/brands/motiondozze"
OTHER="/api/v1/studio/brands/sevenhills"

# Test-only launcher: local silent synthetic clip; no actual Claude or API requests.
LAUNCHER=r'''
import argparse,json,os,subprocess,sys,time
from pathlib import Path
a=argparse.ArgumentParser()
a.add_argument("--request-file",type=Path,required=True)
a.add_argument("--output-dir",type=Path,required=True)
args=a.parse_args()
spec=json.loads(args.request_file.read_text());out=args.output_dir
assert "ANTHROPIC_API_KEY" not in os.environ
print(json.dumps({"type":"system","subtype":"init","session_id":"test-session-1","secret":"NEVER_PERSIST"}),flush=True)
if spec["topic"]=="wait":
 time.sleep(30)
if spec["topic"]=="fail":
 print(json.dumps({"type":"result","subtype":"error","is_error":True,"secret":"NEVER_PERSIST"}),flush=True)
 sys.exit(3)
if spec["topic"]=="no-result":
 sys.exit(0)
if spec["topic"]=="invalid":
 (out/"manifest.json").write_text("{}")
else:
 subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i","color=c=black:s=64x64:r=10","-t","0.5","-an","-c:v","libx264",str(out/"reel.mp4")],check=True)
 manifest={"version":1,"brand_id":spec["brandId"],"project_id":spec["projectId"],"title":"Synthetic test reel","caption":"Test caption","assets":[{"id":"video","path":"reel.mp4","role":"original_video"}]}
 if spec["topic"]=="wrong-brand": manifest["brand_id"]="sevenhills"
 if spec["topic"]=="symlink":
  (out/"bad.mp4").symlink_to(out/"reel.mp4")
 if spec["topic"]=="unregistered":
  (out/"extra.txt").write_text("unregistered")
 if spec["topic"]=="invalid-video":
  (out/"reel.mp4").write_text("not a video")
 (out/"manifest.json").write_text(json.dumps(manifest))
print(json.dumps({"type":"assistant","message":{"content":"NEVER_PERSIST"},"session_id":"test-session-1"}),flush=True)
print(json.dumps({"type":"result","subtype":"success","is_error":False,"session_id":"test-session-1","usage":{"input_tokens":12,"output_tokens":34},"total_cost_usd":0.01,"result":"NEVER_PERSIST"}),flush=True)
'''

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"ffmpeg and ffprobe required for media tests")
class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.launcher=self.root/"test-launcher"
        self.launcher.write_text("#!"+sys.executable+"\n"+LAUNCHER)
        self.launcher.chmod(0o700)
        self.settings=Settings(self.root/"media",self.root/"db.sqlite",TOKEN)
        self.cfg=RunnerConfig(self.launcher,True,"subscription-confirmed",timeout_sec=4)
        self.app=create_app(self.settings,self.cfg)
        self.g=self.app.state.gateway
        self.client=TestClient(self.app,headers={"Authorization":"Bearer "+TOKEN})
    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()
    def submit(self,topic="test",key="unique-key",outputs=None,brand=BR):
        r=self.client.post(brand+"/creative/jobs",json={"topic":topic,"outputs":outputs or ["video","caption"],"idempotency_key":key})
        self.assertEqual(r.status_code,202,r.text);return r.json()
    def job(self,jid,brand=BR):
        return self.client.get(brand+"/creative/jobs/"+jid).json()
    def test_full_handoff(self):
        j=self.submit()
        self.assertEqual(j["status"],"queued")
        self.assertFalse(j["executionStarted"])
        self.assertTrue(Worker(self.g).run_once())
        j=self.job(j["jobId"])
        self.assertEqual(j["status"],"done",j)
        self.assertEqual(j["sessionId"],"test-session-1")
        self.assertEqual(j["usage"]["input_tokens"],12)
        self.assertEqual(j["usage"]["providerEstimatedCostUsd"],.01)
        p=self.client.get(BR+"/projects/"+j["projectId"]).json()
        self.assertEqual(p["originalVideoAssetId"],"video")
        self.assertEqual(p["revision"],1)
        self.assertFalse(p["published"])
        self.assertEqual(p["caption"],"Test caption")
        self.assertEqual(len(list(self.settings.media_root.rglob("*.mp4"))),1)
        self.assertEqual(self.client.get(BR+"/projects/"+j["projectId"]+"/render-plan").json()["action"],"reuse_original")
        self.assertEqual(self.client.post(BR+"/projects/"+j["projectId"]+"/approve",json={"revision":1}).status_code,200)
        event=self.client.get(BR+"/creative/jobs/"+j["jobId"]+"/events").text
        self.assertIn("event: done",event)
        self.assertIn("event: provider_session",event)
        self.assertNotIn("NEVER_PERSIST",event)
        seq=[l for l in event.splitlines() if l.startswith("id: ")][-1].split(": ")[1]
        self.assertEqual(self.client.get(BR+"/creative/jobs/"+j["jobId"]+"/events",headers={"Last-Event-ID":seq}).text,"")
    def test_no_billing_fallback(self):
        # Trust attestation alone isn't sufficient without the subscription mode.
        app=create_app(self.settings,RunnerConfig(self.launcher,True,"api-key",4))
        c=TestClient(app,headers={"Authorization":"Bearer "+TOKEN})
        r=c.post(BR+"/creative/jobs",json={"topic":"test","idempotency_key":"no-billing"}).json()
        self.assertEqual(r["status"],"blocked"); self.assertFalse(r["executionStarted"])
        self.assertFalse(Worker(app.state.gateway).run_once())
    def test_hybrid_pending_b3(self):
        j=self.client.post(BR+"/creative/jobs",json={"topic":"test","engine":"claude-gpt","idempotency_key":"hybrid-test"}).json()
        self.assertEqual(j["status"],"blocked")
        self.assertIn("B3",j["reason"])
        self.assertFalse(Worker(self.g).run_once())
    def test_stream_observes_active_to_done(self):
        j=self.submit()
        t=threading.Thread(target=Worker(self.g).run_once)
        t.start()
        try:
            r=self.client.get(BR+"/creative/jobs/"+j["jobId"]+"/events")
            self.assertIn("event: queued",r.text)
            self.assertIn("event: running",r.text)
            self.assertIn("event: done",r.text)
        finally:t.join(timeout=10)
        self.assertFalse(t.is_alive())
    def test_untrusted_launcher_permissions(self):
        self.launcher.chmod(0o777)
        self.assertFalse(self.g.available)
        self.assertEqual(self.submit()["status"],"blocked")
    def test_no_double_claim(self):
        j=self.submit()
        self.assertEqual(self.g.claim("worker-one")["id"],j["jobId"])
        self.assertIsNone(self.g.claim("worker-two"))
    def test_resubmission_idempotent(self):
        j=self.submit()
        self.assertEqual(self.submit()["jobId"],j["jobId"])
        r=self.client.post(BR+"/creative/jobs",json={"topic":"different","idempotency_key":"unique-key"})
        self.assertEqual(r.status_code,409)
    def test_cancel_queued(self):
        j=self.submit()
        r=self.client.post(BR+"/creative/jobs/"+j["jobId"]+"/cancel").json()
        self.assertEqual(r["status"],"cancelled")
        self.assertFalse(Worker(self.g).run_once())
    def test_cancel_running(self):
        j=self.submit("wait")
        t=threading.Thread(target=Worker(self.g).run_once);t.start()
        try:
            limit=time.monotonic()+3
            while time.monotonic()<limit and self.job(j["jobId"])["status"]!="running":time.sleep(.05)
            self.assertEqual(self.job(j["jobId"])["status"],"running")
            r=self.client.post(BR+"/creative/jobs/"+j["jobId"]+"/cancel").json()
            self.assertEqual(r["status"],"cancelling")
        finally:t.join(timeout=8)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.job(j["jobId"])["status"],"cancelled")
    def test_failed_provider(self):
        j=self.submit("fail");Worker(self.g).run_once()
        p=self.job(j["jobId"]);self.assertEqual(p["status"],"needs_review");self.assertEqual(p["exitCode"],3)
        self.assertIsNone(p["projectId"]);self.assertFalse(Worker(self.g).run_once())
    def test_missing_terminal_event(self):
        j=self.submit("no-result");Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
    def test_invalid_manifest(self):
        j=self.submit("invalid");Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
        self.assertEqual(self.client.get(BR+"/projects").json()["projects"],[])
    def test_required_deliverable_missing(self):
        j=self.submit(outputs=["video","cover","native_project"]);Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
        self.assertEqual(self.client.get(BR+"/projects").json()["projects"],[])
    def test_wrong_brand_artifacts(self):
        j=self.submit("wrong-brand");Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
        self.assertEqual(self.client.get(OTHER+"/projects").json()["projects"],[])
    def test_reject_output_symlink(self):
        j=self.submit("symlink");Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
    def test_reject_unregistered_file(self):
        j=self.submit("unregistered");Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
    def test_reject_invalid_video(self):
        j=self.submit("invalid-video");Worker(self.g).run_once()
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
    def test_reject_cross_brand_job(self):
        j=self.submit()
        self.assertEqual(self.client.get(OTHER+"/creative/jobs/"+j["jobId"]).status_code,404)
        self.assertEqual(self.client.post(OTHER+"/creative/jobs/"+j["jobId"]+"/cancel").status_code,404)
    def test_timeout_no_auto_retry(self):
        j=self.submit("wait");Worker(self.g).run_once()
        result=self.job(j["jobId"]);self.assertEqual(result["status"],"needs_review")
        self.assertIn("timed out",result["reason"])
        self.assertFalse(Worker(self.g).run_once())
    def test_stale_claim_quarantine(self):
        j=self.submit()
        next_job=self.submit(key="queued-second")
        self.g.claim("lost-worker")
        with self.g.store.tx(write=True) as db:
            db.execute("UPDATE jobs SET heartbeat=? WHERE id=?",(time.time()-400,j["jobId"]))
        self.assertEqual(self.g.mark_stale(120),[j["jobId"]])
        self.assertEqual(self.job(j["jobId"])["status"],"needs_review")
        self.assertIsNone(self.g.claim("other-worker"))
        self.assertTrue(self.g.acknowledge_stopped(j["jobId"]))
        self.assertEqual(self.g.claim("other-worker")["id"],next_job["jobId"])
    def test_restart_preserves_done_job(self):
        j=self.submit();Worker(self.g).run_once()
        app=create_app(self.settings,self.cfg)
        self.assertEqual(app.state.gateway.get("motiondozze",j["jobId"])["status"],"done")
        self.assertIsNone(app.state.gateway.claim("new-worker"))
    def test_artifact_recovery_without_second_execution(self):
        j=self.submit();Worker(self.g).run_once()
        finished=self.job(j["jobId"])
        with self.g.store.tx(write=True) as db:
            db.execute("UPDATE jobs SET status='needs_review',result_project_id=NULL,result_revision=NULL WHERE id=?",(j["jobId"],))
        result=reconcile_completed_folder(self.g,j["jobId"])
        self.assertEqual(result["projectId"],finished["projectId"])
        self.assertEqual(result["status"],"done")
        self.assertEqual(len(self.client.get(BR+"/projects").json()["projects"]),1)
        self.assertFalse(Worker(self.g).run_once())
    def test_cli_auth_status_gate_with_local_fake(self):
        p=self.root/"auth-fixture"
        p.write_text("#!"+sys.executable+"\nimport json; print(json.dumps({'authMethod':'claude.ai'}))\n")
        p.chmod(0o700)
        check_auth(str(p),{},self.root)
        p.write_text("#!"+sys.executable+"\nimport json; print(json.dumps({'authMethod':'api_key'}))\n")
        with self.assertRaisesRegex(RuntimeError,"subscription_authentication"):
            check_auth(str(p),{},self.root)
    def test_auth_preflight_rejects_api_key(self):
        with self.assertRaisesRegex(RuntimeError,"alternate_provider"):
            check_auth("/not/a/real/binary",{"ANTHROPIC_API_KEY":"fake-test"},self.root)
if __name__=="__main__":unittest.main()
