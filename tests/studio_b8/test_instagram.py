import json,time,tempfile,unittest,subprocess,shutil
from pathlib import Path
from datetime import datetime,timezone,timedelta
from urllib.parse import urlsplit,parse_qs
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from app.studio.b8.studio_backend.app import create_app
from app.studio.b8.studio_backend.core import Settings,BRANDS
from app.studio.b8.studio_backend.instagram import InstagramConfig,Meta,REQUIRED,INSIGHTS,InstagramPublisher,RoutedBridge
from app.studio.b8.studio_backend.publishing import PublishConfig,PublishWorker,PublishBridge
import httpx

ROOT="/api/v1/studio";BR=ROOT+"/brands/motiondozze";SH=ROOT+"/brands/sevenhills"
TOKEN="studio-operator-development-12345"
class InstagramTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.folder=Path(self.tmp.name)
        self.key=Fernet.generate_key().decode()
        self.cfg=InstagramConfig(True,"12345","secret-just-for-mock-transport",self.key,"https://studio.example.test","v25.0",True,True)
        self.ref="1001";self.name="fixture_creator";self.calls=[];self.permissions=list(REQUIRED)+[INSIGHTS];self.create_count=0;self.publish_count=0;self.processing=False;self.fail_publish=False;self.fail_verify=False
        self.meta=Meta(self.cfg,httpx.MockTransport(self.handler))
        self.app=create_app(Settings(self.folder/"media",self.folder/"db.sqlite",TOKEN),publish_config=PublishConfig(),instagram_config=self.cfg,instagram_meta=self.meta)
        self.client=TestClient(self.app,headers={"Authorization":"Bearer "+TOKEN});self.ig=self.app.state.instagram;self.p=self.app.state.publishing
    def tearDown(self):self.client.close();self.tmp.cleanup()
    def handler(self,req):
        self.calls.append((req.method,req.url.host,req.url.path))
        path=req.url.path
        if path=="/oauth/access_token":
            form=parse_qs(req.content.decode());self.assertEqual(form["redirect_uri"],[self.cfg.callback]);self.assertEqual(form["grant_type"],["authorization_code"])
            return httpx.Response(200,json={"data":[{"access_token":"short-private-token","user_id":self.ref,"permissions":self.permissions}]})
        if path=="/access_token":return httpx.Response(200,json={"access_token":"long-private-token","expires_in":5184000})
        if path=="/refresh_access_token":return httpx.Response(200,json={"access_token":"rotated-private-token","expires_in":5184000})
        self.assertIn(req.headers.get("authorization"),("Bearer long-private-token","Bearer rotated-private-token"))
        if path.endswith("/me"):return httpx.Response(200,json={"user_id":self.ref,"username":self.name})
        if path.endswith("/media"):
            self.create_count+=1;form=parse_qs(req.content.decode())
            self.assertEqual(form["media_type"],["REELS"]);self.assertTrue(form["video_url"][0].startswith(self.cfg.public_origin+ROOT+"/oauth/instagram/media/"));self.media_url=form["video_url"][0]
            return httpx.Response(200,json={"id":"9001"})
        if path.endswith("/9001"):return httpx.Response(200,json={"status_code":"IN_PROGRESS" if self.processing else "FINISHED"})
        if path.endswith("/media_publish"):
            self.publish_count+=1
            if self.fail_publish:raise httpx.ReadTimeout("mock uncertain response")
            return httpx.Response(200,json={"id":"8001"})
        if path.endswith("/8001"):
            if self.fail_verify:return httpx.Response(500,json={"error":{"code":2}})
            return httpx.Response(200,json={"id":"8001","permalink":"https://www.instagram.com/reel/test/","timestamp":datetime.now(timezone.utc).isoformat(),"media_type":"VIDEO"})
        raise AssertionError("unexpected mock call")
    def start(self,br=BR,reconnect=None):
        r=self.client.post(br+"/oauth/instagram/start",json={"reconnect_account_id":reconnect});self.assertEqual(r.status_code,200,r.text)
        u=urlsplit(r.json()["authorizationUrl"]);self.assertEqual(u.hostname,"www.instagram.com")
        q=parse_qs(u.query);self.assertIn(REQUIRED[0],q["scope"][0]);return q["state"][0]
    def callback(self,state,**params):
        return self.client.get(ROOT+"/oauth/instagram/callback",params={"state":state,**params},follow_redirects=False)
    def candidate(self,br=BR,reconnect=None):
        r=self.callback(self.start(br,reconnect),code="test-auth-code")
        self.assertEqual(r.status_code,303,r.text);q=parse_qs(urlsplit(r.headers["location"]).query)
        self.assertEqual(q["oauth"],["review"]);return q["candidate"][0]
    def connect(self,br=BR):
        cid=self.candidate(br);r=self.client.post(br+"/oauth/instagram/confirm",json={"candidate_id":cid,"confirm_account":True});self.assertEqual(r.status_code,200,r.text)
        return r.json()["accountId"]
    def test_scope_three_brands_no_aquakart(self):
        self.assertEqual(set(BRANDS),{"motiondozze","svskhd","sevenhills"})
        self.assertEqual(self.client.get(ROOT+"/brands/aquakart/accounts").status_code,404)
        self.assertEqual(self.client.post(ROOT+"/brands/aquakart/oauth/instagram/start",json={}).status_code,404)
        self.assertEqual(self.client.get(SH+"/accounts").status_code,200)
    def test_oauth_confirm_only_then_connected_and_no_token(self):
        cid=self.candidate()
        self.assertEqual(self.client.get(BR+"/accounts").json()["accounts"],[])
        self.assertEqual(self.client.post(SH+"/oauth/instagram/confirm",json={"candidate_id":cid,"confirm_account":True}).status_code,404)
        r=self.client.post(BR+"/oauth/instagram/confirm",json={"candidate_id":cid,"confirm_account":True});self.assertEqual(r.status_code,200,r.text)
        a=self.client.get(BR+"/accounts").json()["accounts"][0];self.assertEqual(a["username"],self.name);self.assertTrue(a["publisherAvailable"]);self.assertNotIn("token",a)
        with self.p.store.tx() as db:
            row=db.execute("SELECT token FROM instagram_credentials").fetchone()
            self.assertNotIn(b"long-private-token",row["token"])
        self.assertEqual(self.client.post(BR+"/oauth/instagram/confirm",json={"candidate_id":cid,"confirm_account":True}).status_code,404)
    def test_state_replay_missing_expired_and_denied(self):
        self.assertEqual(self.callback("bad",code="x").status_code,400)
        state=self.start();r=self.callback(state,error="denied");self.assertIn("oauth=cancelled",r.headers["location"])
        self.assertEqual(self.callback(state,code="x").status_code,400)
        state=self.start()
        with self.p.store.tx(write=True) as db:db.execute("UPDATE instagram_oauth SET expires=0")
        self.assertEqual(self.callback(state,code="x").status_code,400)
        self.assertEqual(self.calls,[])
    def test_missing_scope_fails_closed(self):
        self.permissions=[REQUIRED[0]]
        r=self.callback(self.start(),code="x")
        self.assertIn("oauth=failed",r.headers["location"]);self.assertEqual(self.ig.candidates("motiondozze")["candidates"],[])
    def test_cross_brand_identity_and_wrong_reconnect(self):
        aid=self.connect();r=self.callback(self.start(SH),code="x");self.assertIn("oauth=account_in_use",r.headers["location"])
        self.ref="1002";self.name="some.other";r=self.callback(self.start(BR,aid),code="x");self.assertIn("oauth=wrong_account",r.headers["location"])
        self.assertEqual(self.client.get(BR+"/accounts").json()["accounts"][0]["username"],"fixture_creator")
    def test_refresh_and_local_disconnect(self):
        aid=self.connect()
        with self.p.store.tx(write=True) as db:db.execute("UPDATE instagram_credentials SET expires=?,issued=?",(time.time()+3600,time.time()-2*86400))
        self.assertEqual(self.ig.refresh_due()["refreshed"],1)
        self.assertEqual(self.ig.token("motiondozze",aid,self.ref),"rotated-private-token")
        self.assertEqual(self.client.post(SH+"/accounts/"+aid+"/disconnect-instagram").status_code,404)
        self.assertEqual(self.client.post(BR+"/accounts/"+aid+"/disconnect-instagram").json()["connected"],False)
        self.assertFalse(self.client.get(BR+"/accounts").json()["accounts"][0]["connected"])
    def test_disabled_config_fail_closed(self):
        self.ig.cfg=InstagramConfig()
        self.assertEqual(self.client.post(BR+"/oauth/instagram/start",json={}).status_code,503)
        self.assertEqual(self.client.get(ROOT+"/health").json()["capabilities"]["instagramOAuth"],False)
    def create_reel(self):
        if not shutil.which("ffmpeg"):self.skipTest("ffmpeg unavailable")
        aid=self.connect();f=self.folder/"media"/"motiondozze"/"reel";f.mkdir(parents=True)
        subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=c=black:s=64x96:r=24","-t","4","-c:v","libx264","-pix_fmt","yuv420p",str(f/"reel.mp4")],check=True)
        (f/"manifest.json").write_text(json.dumps({"version":1,"brand_id":"motiondozze","project_id":"reel","title":"Test reel","caption":"fixture only","assets":[{"id":"v","path":"reel.mp4","role":"original_video"}]}))
        self.assertEqual(self.client.post(BR+"/imports",json={"folder":"reel"}).status_code,200)
        aid2=self.client.post(BR+"/projects/reel/approve",json={"revision":1}).json()["approvalId"]
        r=self.client.post(BR+"/publications",json={"approval_id":aid2,"idempotency_key":"test-ig-schedule","confirm_schedule":True,"destinations":[{"account_id":aid,"at":datetime.now(timezone.utc).isoformat()}]})
        self.assertEqual(r.status_code,202,r.text)
        return r.json()["destinations"][0]["targetId"]
    def worker(self):return PublishWorker(self.p,RoutedBridge(self.ig,PublishBridge(self.p.cfg))).run_once()
    def status(self,tid):return self.client.get(BR+"/publication-targets/"+tid).json()["status"]
    def due(self):
        with self.p.store.tx(write=True) as db:db.execute("UPDATE publication_targets SET next_verify_epoch=0 WHERE status='pending_verification'")
    def test_real_fixture_reel_process_publish_verify(self):
        tid=self.create_reel();self.assertTrue(self.worker());self.assertEqual(self.status(tid),"pending_verification")
        # Scoped ephemeral delivery, not a public directory. Head and range requests work.
        path=urlsplit(self.media_url).path
        self.assertEqual(self.client.get(path,headers={"Range":"bytes=0-19"}).status_code,206)
        self.assertEqual(self.client.head(path).status_code,200)
        self.processing=True;self.due();self.worker();self.assertEqual(self.status(tid),"pending_verification");self.assertEqual(self.publish_count,0)
        self.processing=False;self.fail_verify=True;self.due();self.worker();self.assertEqual(self.status(tid),"pending_verification");self.assertEqual(self.publish_count,1)
        self.fail_verify=False;self.due();self.worker()
        self.assertEqual(self.status(tid),"published");self.assertEqual(self.create_count,1);self.assertEqual(self.publish_count,1)
        self.assertEqual(self.client.get(path).status_code,404)
    def test_unknown_publish_never_retries(self):
        tid=self.create_reel();self.worker();self.due();self.fail_publish=True;self.worker()
        self.assertEqual(self.status(tid),"needs_review");self.assertFalse(self.worker());self.assertEqual(self.publish_count,1)
        self.assertEqual(self.client.post(BR+"/publication-targets/"+tid+"/retry").status_code,409)
