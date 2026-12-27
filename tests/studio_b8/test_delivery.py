import json, tempfile, unittest, os, shutil, subprocess
from pathlib import Path
from datetime import datetime,timezone,timedelta
from fastapi.testclient import TestClient
from fastapi import HTTPException
from app.studio.b8.studio_backend.app import create_app
from app.studio.b8.studio_backend.core import Settings
from app.studio.b8.studio_backend.publishing import PublishConfig,PublishWorker,PublishBridge,VerifiedAccount
from app.studio.b8.studio_backend.analytics import AnalyticsConfig,Observation,Metrics,ReportRequest,AnalyticsWorker
from app.studio.b8.studio_backend.retention import CleanupConfig
import httpx

BR="/api/v1/studio/brands/motiondozze"
P=BR+"/projects/test-reel"
TOKEN="test-development-not-production-key"
def ago(days):return datetime.now(timezone.utc)-timedelta(days=days)
class Bridge:
    def __init__(self,state="published"):self.state=state;self.calls=[]
    def invoke(self,r,snap,video,cover):
        self.calls.append((r["mode"],r["account_ref"],video,cover))
        if self.state=="timeout":raise TimeoutError()
        out={"status":self.state,"accountRef":r["account_ref"],"platform":r["platform"]}
        if self.state=="rejected_before_upload":out["uploadStarted"]=False
        if self.state=="pending_verification":out["providerRef"]="pending-1"
        if self.state=="published":out.update(verified=True,postId="post-"+r["account_id"],postUrl="https://example.test/reels/"+r["account_id"],publishedAt=ago(10).isoformat(),providerRef=r["provider_ref"])
        return out
class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();root=Path(self.temp.name);self.root=root/"media"
        self.folder=self.root/"motiondozze"/"test-reel";self.folder.mkdir(parents=True)
        self.video=self.folder/"reel.mp4";self.video.write_bytes(b"local-fixture-only")
        self.cover=self.folder/"cover.png";self.cover.write_bytes(b"cover-fixture")
        (self.folder/"source.json").write_text("{}")
        (self.folder/"manifest.json").write_text(json.dumps({"version":1,"brand_id":"motiondozze","project_id":"test-reel","title":"Test","caption":"Original","assets":[{"id":"v","path":"reel.mp4","role":"original_video"},{"id":"c","path":"cover.png","role":"cover"},{"id":"s","path":"source.json","role":"source"}]}))
        self.app=create_app(Settings(self.root,root/"db.sqlite",TOKEN),publish_config=PublishConfig("https://example.test/publish",TOKEN,True,True),analytics_config=AnalyticsConfig("https://example.test/analytics",TOKEN,True,True),cleanup_config=CleanupConfig(True,str(self.root)))
        self.c=TestClient(self.app,headers={"Authorization":"Bearer "+TOKEN});self.s=self.app.state.publishing;self.a=self.app.state.analytics;self.r=self.app.state.retention
        self.assertEqual(self.c.post(BR+"/imports",json={"folder":"test-reel"}).status_code,200)
        for p in ("instagram","youtube","threads"):
            self.s.register_verified_account("motiondozze",VerifiedAccount(id=p,platform=p,account_ref=p+"-account",display_name="Test "+p,connected=True))
        self.scheduled_at=ago(10).isoformat();self.approval=self.c.post(P+"/approve",json={"revision":1}).json()["approvalId"]
    def tearDown(self):self.c.close();self.temp.cleanup()
    def schedule(self,accounts=("instagram",),key="schedule-key",at=None,approval=None,confirm=True):
        return self.c.post(BR+"/publications",json={"approval_id":approval or self.approval,"destinations":[{"account_id":p,"at":at or self.scheduled_at} for p in accounts],"idempotency_key":key,"confirm_schedule":confirm})
    def sched(self,*a,**kw):
        r=self.schedule(*a,**kw);self.assertEqual(r.status_code,202,r.text);return r.json()["destinations"]
    def worker(self,b=None):
        b=b or Bridge();w=PublishWorker(self.s,b);self.assertTrue(w.run_once());return b
    def get(self,t):return self.c.get(BR+"/publication-targets/"+t["targetId"]).json()
    def published(self):
        t=self.sched()[0];self.worker();return self.get(t)
    def test_exact_approval_direct_and_idempotent(self):
        t=self.sched()[0];self.assertEqual(self.sched()[0]["targetId"],t["targetId"])
        self.assertEqual(self.schedule(key="another-key").status_code,409)
        b=self.worker();self.assertEqual(b.calls[0][2],self.video);self.assertEqual(self.get(t)["status"],"published")
        self.assertEqual(self.get(t)["postId"],"post-instagram")
        self.assertTrue(self.c.get(P).json()["published"])
        self.assertEqual(self.c.get("/api/v1/studio/brands/sevenhills/publication-targets/"+t["targetId"]).status_code,404)
    def test_schedule_confirmation_current_timezone_and_account(self):
        self.assertEqual(self.schedule(confirm=False).status_code,422)
        self.assertEqual(self.schedule(at="2026-01-01T12:00:00").status_code,422)
        self.assertEqual(self.schedule(accounts=("unknown",)).status_code,409)
        self.c.patch(P,json={"base_revision":1,"caption":"updated"})
        self.assertEqual(self.schedule().status_code,409)
        self.assertEqual(self.schedule(approval="non-existent").status_code,409)
    def test_future_due_and_cancel(self):
        t=self.sched(at=(ago(-1)).isoformat())[0]
        self.assertFalse(PublishWorker(self.s,Bridge()).run_once())
        r=self.c.post(BR+"/publication-targets/"+t["targetId"]+"/cancel");self.assertEqual(r.json()["status"],"cancelled")
        self.assertEqual(self.sched(key="new-schedule")[0]["status"],"scheduled")
    def test_multi_platform_retry_only_failed(self):
        ts=self.sched(("instagram","youtube","threads"))
        self.worker(Bridge("rejected_before_upload"));self.worker();self.worker()
        failed=[t for t in ts if self.get(t)["status"]=="failed"];self.assertEqual(len(failed),1)
        self.assertEqual(self.c.post(BR+"/publication-targets/"+failed[0]["targetId"]+"/retry").status_code,200)
        b=self.worker();self.assertEqual(len(b.calls),1)
        self.assertTrue(all(self.get(t)["status"]=="published" for t in ts))
    def test_pending_verify_no_reupload(self):
        t=self.sched()[0];self.worker(Bridge("pending_verification"))
        self.assertEqual(self.get(t)["status"],"pending_verification")
        with self.s.store.tx(write=True) as db:db.execute("UPDATE publication_targets SET next_verify_epoch=0")
        b=self.worker();self.assertEqual(b.calls[0][0],"verify");self.assertIsNone(b.calls[0][2]);self.assertEqual(self.get(t)["status"],"published")
    def test_uncertain_no_automatic_retry(self):
        t=self.sched()[0];self.worker(Bridge("timeout"));self.assertEqual(self.get(t)["status"],"needs_review")
        self.assertEqual(self.c.post(BR+"/publication-targets/"+t["targetId"]+"/retry").status_code,409)
        self.assertEqual(self.c.post(BR+"/publication-targets/"+t["targetId"]+"/cancel").status_code,409)
        self.assertFalse(PublishWorker(self.s,Bridge()).run_once())
    def test_changed_asset_prevents_send(self):
        t=self.sched()[0];self.video.write_bytes(b"changed");b=self.worker()
        self.assertEqual(b.calls,[]);self.assertEqual(self.get(t)["reason"],"local_media_validation_failed")
    def test_calendar_outbox_and_ack(self):
        self.sched();self.worker()
        events=self.c.get(BR+"/calendar/outbox").json()["events"];self.assertEqual([e["event"] for e in events],["scheduled","sending","published"])
        self.assertEqual(len({e["payload"]["eventId"] for e in events}),1)
        seq=events[0]["sequence"];self.assertEqual(self.c.post(BR+"/calendar/outbox/"+str(seq)+"/ack").status_code,200)
        self.assertEqual(len(self.c.get(BR+"/calendar/outbox").json()["events"]),2)
        self.assertEqual(self.c.get(BR+"/calendar").json()["events"][0]["status"],"published")
    def test_disabled_bridge_does_not_claim(self):
        self.s.cfg=PublishConfig();t=self.sched()[0]
        self.assertFalse(PublishWorker(self.s,Bridge()).run_once());self.assertEqual(self.get(t)["status"],"scheduled")
    def test_duplicate_after_metadata_revision(self):
        self.published();self.c.patch(P,json={"base_revision":1,"caption":"updated"})
        aid=self.c.post(P+"/approve",json={"revision":2}).json()["approvalId"]
        self.assertEqual(self.schedule(key="next-revision",approval=aid).status_code,409)
    def observation(self,t,days,**m):
        return Observation(platform=t["platform"],accountRef=t["accountId"]+"-account",postId=t["postId"],observedAt=ago(days),metrics=Metrics(**m))
    def test_report_delta_missing_and_deterministic(self):
        t=self.published();self.a.record("motiondozze",t["targetId"],self.observation(t,8,views=100,likes=5))
        self.a.record("motiondozze",t["targetId"],self.observation(t,1,views=200,likes=4,shares=9,completion_rate=.4))
        req=ReportRequest(start=ago(7),end=ago(.5));r=self.a.report("motiondozze",req)
        self.assertEqual(r["summary"]["metrics"]["views"]["knownSubtotal"],100)
        self.assertIsNone(r["summary"]["metrics"]["shares"]["knownSubtotal"])
        self.assertEqual(r["posts"][0]["deltas"]["likes"],-1)
        self.assertTrue(r["posts"][0]["negativeCorrection"])
        self.assertEqual(r["reportId"],self.a.report("motiondozze",req)["reportId"])
        self.assertEqual(self.c.get(BR+"/analytics/reports/"+r["reportId"]).status_code,200)
    def test_report_new_post_zero_baseline(self):
        t=self.published();self.a.record("motiondozze",t["targetId"],self.observation(t,1,views=30))
        r=self.a.report("motiondozze",ReportRequest(start=ago(11),end=ago(.5)))
        self.assertEqual(r["summary"]["metrics"]["views"]["knownSubtotal"],30)
        self.assertIsNone(r["posts"][0]["deltas"]["shares"])
    def test_report_no_inside_observation_not_zero(self):
        t=self.published();self.a.record("motiondozze",t["targetId"],self.observation(t,8,views=30))
        r=self.a.report("motiondozze",ReportRequest(start=ago(7),end=ago(.5)))
        self.assertIsNone(r["posts"][0]["deltas"]["views"])
    def test_metrics_identity_and_worker(self):
        t=self.published()
        obs=self.observation(t,1,views=25);obs.postId="wrong-id"
        with self.assertRaises(HTTPException):self.a.record("motiondozze",t["targetId"],obs)
        obs.postId=t["postId"]
        def handler(req):
            self.assertEqual(json.loads(req.content)["postId"],t["postId"])
            return httpx.Response(200,json=obs.model_dump(mode="json"))
        self.assertEqual(AnalyticsWorker(self.a,httpx.MockTransport(handler)).run_once()["recorded"],1)
        self.assertEqual(self.c.get(BR+"/analytics/targets/"+t["targetId"]).json()["snapshots"][0]["metrics"]["views"],25)
    def test_retention_blocked_before_publish_and_age(self):
        self.assertIn("no_publications",self.r.preview("motiondozze","test-reel")["reasons"])
        self.sched();self.assertIn("all_destinations_not_verified",self.r.preview("motiondozze","test-reel")["reasons"])
        self.worker();self.assertIn("retention_period",self.r.preview("motiondozze","test-reel")["reasons"])
    def plan(self):
        self.published()
        return self.r.create_plan("motiondozze","test-reel",clock=ago(-8))
    def test_quarantine_then_purge_only_video(self):
        p=self.plan();n=self.video.stat().st_size
        q=self.r.quarantine(p["planId"],p["fingerprint"],clock=ago(-8))
        self.assertEqual(q["bytesReclaimed"],0);self.assertFalse(self.video.exists());self.assertTrue(self.cover.exists())
        self.assertEqual(self.c.patch(P,json={"base_revision":1,"caption":"edit"}).status_code,409)
        self.assertEqual(self.c.post(P+"/approve",json={"revision":1}).status_code,409)
        self.assertEqual(self.c.get(P).json()["retentionState"],"archived")
        self.assertEqual(self.c.get(P+"/assets/v").status_code,409)
        self.assertEqual(self.r.purge(p["planId"],p["fingerprint"])["bytesReclaimed"],n)
        self.assertTrue((self.folder/"source.json").exists());self.assertTrue(self.cover.exists())
    def test_pinned_or_changed_plan_blocks_quarantine(self):
        p=self.plan();self.c.patch(P+"/retention",json={"days":7,"pinned":True})
        with self.assertRaises(HTTPException):self.r.quarantine(p["planId"],p["fingerprint"],clock=ago(-8))
        self.assertTrue(self.video.exists())
    def test_cleanup_disabled_wrong_fingerprint_and_shared_media(self):
        p=self.plan();self.r.cfg=CleanupConfig()
        with self.assertRaises(HTTPException):self.r.quarantine(p["planId"],p["fingerprint"],clock=ago(-8))
        self.r.cfg=CleanupConfig(True,str(self.root))
        with self.assertRaises(HTTPException):self.r.quarantine(p["planId"],"wrong",clock=ago(-8))
        os.link(self.video,self.folder/"shared")
        self.assertFalse(self.r.preview("motiondozze","test-reel",clock=ago(-8))["eligible"])
        self.assertTrue(self.video.exists())
    def test_cleanup_pending_other_destination(self):
        ts=self.sched(("instagram","youtube"));self.worker()
        self.assertIn("all_destinations_not_verified",self.r.preview("motiondozze","test-reel",clock=ago(-8))["reasons"])
    def test_stale_cleanup_after_edit(self):
        p=self.plan();self.c.patch(P,json={"base_revision":1,"caption":"updated"})
        with self.assertRaises(HTTPException):self.r.quarantine(p["planId"],p["fingerprint"],clock=ago(-8))
        self.assertTrue(self.video.exists())

    def test_http_bridge_multipart_contract(self):
        t=self.sched()[0]
        def handler(request):
            self.assertEqual(request.headers["idempotency-key"],t["targetId"])
            self.assertEqual(request.headers["authorization"],"Bearer "+TOKEN)
            self.assertIn(b"local-fixture-only",request.read())
            self.assertIn(b"instagram-account",request.content)
            return httpx.Response(200,json={"status":"published","verified":True,"platform":"instagram","accountRef":"instagram-account","postId":"test-post","postUrl":"https://example.test/p/test","publishedAt":ago(10).isoformat()})
        self.assertTrue(PublishWorker(self.s,PublishBridge(self.s.cfg,httpx.MockTransport(handler))).run_once())
        self.assertEqual(self.get(t)["status"],"published")
    def test_interrupted_worker_recovery_never_resends(self):
        t=self.sched()[0];self.assertIsNotNone(self.s.claim())
        self.assertFalse(PublishWorker(self.s,Bridge()).run_once())
        self.assertEqual(self.s.recover_interrupted("motiondozze",t["targetId"])["status"],"needs_review")
        self.assertFalse(PublishWorker(self.s,Bridge()).run_once())
    def test_purge_wrong_plan_and_changed_media(self):
        p=self.plan()
        self.r.quarantine(p["planId"],p["fingerprint"],clock=ago(-8))
        with self.assertRaises(HTTPException):self.r.purge(p["planId"],"wrong")
        dest=next((self.root/".studio-quarantine").rglob("*.media"))
        dest.write_bytes(b"changed")
        with self.assertRaises(HTTPException):self.r.purge(p["planId"],p["fingerprint"])
        self.assertTrue(dest.exists())
