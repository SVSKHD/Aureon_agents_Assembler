import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path
from fastapi.testclient import TestClient
from app.studio.b8.studio_backend.app import create_app
from app.studio.b8.studio_backend.core import Settings
from app.studio.b8.studio_backend.gateway import RunnerConfig
from app.studio.b8.studio_backend.providers import ProviderConfig
from app.studio.b8.studio_backend.rendering import RenderConfig,RenderWorker,media_info

BR="/api/v1/studio/brands/motiondozze"
P=BR+"/projects/reel-test"
TOKEN="dev-render-test-not-a-production-secret"

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"need ffmpeg and ffprobe")
class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        root=Path(self.tmp.name);self.root=root
        self.folder=root/"media"/"motiondozze"/"reel-test";self.folder.mkdir(parents=True)
        self.source=self.folder/"reel.mp4"
        # Short silent original fixture, 20 frames at 10 fps, AAC silent audio.
        subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=black:s=64x96:r=10","-f","lavfi","-i","anullsrc=r=48000:cl=mono","-t","2","-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac",str(self.source)],check=True)
        self.manifest={"version":1,"brand_id":"motiondozze","project_id":"reel-test","title":"Test reel","assets":[{"id":"vid","path":"reel.mp4","role":"original_video"}]}
        (self.folder/"manifest.json").write_text(json.dumps(self.manifest))
        self.app=create_app(Settings(root/"media",root/"db.sqlite",TOKEN),RunnerConfig(),ProviderConfig(),RenderConfig(True,2,60))
        self.c=TestClient(self.app,headers={"Authorization":"Bearer "+TOKEN})
        self.worker=RenderWorker(self.app.state.renders)
        r=self.c.post(BR+"/imports",json={"folder":"reel-test"});self.assertEqual(r.status_code,200,r.text)
    def tearDown(self):self.c.close();self.tmp.cleanup()
    def edit(self,segments=None,rev=1):
        r=self.c.post(P+"/frame-edits",json={"base_revision":rev,"segments":segments or [{"start":0,"end":5},{"start":10,"end":15}]})
        self.assertEqual(r.status_code,200,r.text);return r.json()
    def render(self,rev=2,key="render-key",profile="source"):
        r=self.c.post(P+"/renders",json={"revision":rev,"idempotency_key":key,"profile":profile})
        self.assertEqual(r.status_code,202,r.text);return r.json()
    def status(self,j):return self.c.get(BR+"/render-jobs/"+j["jobId"]).json()
    def test_original_reuse_unchanged(self):
        r=self.render(rev=1)
        self.assertEqual(r["status"],"reuse_original")
        self.assertFalse(self.worker.run_once())
        self.assertEqual(self.c.post(P+"/approve",json={"revision":1}).status_code,200)
    def test_frame_edit_export_approve_exact(self):
        original=self.source.read_bytes()
        p=self.edit();self.assertEqual(p["revision"],2);self.assertTrue(p["renderRequired"])
        self.assertEqual(self.c.post(P+"/approve",json={"revision":2}).status_code,409)
        j=self.render();self.assertEqual(j["status"],"queued")
        self.assertTrue(self.worker.run_once())
        done=self.status(j);self.assertEqual(done["status"],"done",done)
        output=self.c.get(done["url"]);self.assertEqual(output.status_code,200)
        tmp=self.root/"verified.mp4";tmp.write_bytes(output.content)
        m=media_info(tmp);self.assertEqual(m["frames"],10);self.assertTrue(m["audio"]);self.assertEqual(m["codec"],"h264")
        result=self.c.post(P+"/approve",json={"revision":2,"render_job_id":j["jobId"]})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()["videoAssetId"],done["assetId"])
        self.assertEqual(self.source.read_bytes(),original)
    def test_metadata_edit_cache_reuse(self):
        self.edit();j=self.render();self.worker.run_once();a=self.status(j)
        self.assertEqual(a["status"],"done",a)
        p=self.c.patch(P,json={"base_revision":2,"caption":"New caption"}).json()
        self.assertEqual(p["revision"],3)
        b=self.render(rev=3,key="render-next")
        self.assertEqual(b["status"],"done");self.assertEqual(b["assetId"],a["assetId"])
        self.assertFalse(self.worker.run_once())
        self.assertEqual(self.c.post(P+"/approve",json={"revision":3,"render_job_id":j["jobId"]}).status_code,409)
        self.assertEqual(self.c.post(P+"/approve",json={"revision":3,"render_job_id":b["jobId"]}).status_code,200)
    def test_bounds_and_stale(self):
        r=self.c.post(P+"/frame-edits",json={"base_revision":1,"segments":[{"start":0,"end":9999}]})
        self.assertEqual(r.status_code,422)
        self.edit()
        r=self.c.post(P+"/frame-edits",json={"base_revision":1,"segments":[{"start":1,"end":2}]})
        self.assertEqual(r.status_code,409)
    def test_cancel_queued(self):
        self.edit();j=self.render()
        self.assertEqual(self.c.post(BR+"/render-jobs/"+j["jobId"]+"/cancel").json()["status"],"cancelled")
        self.assertFalse(self.worker.run_once())
    def test_render_asset_tamper_blocks_approval(self):
        self.edit();j=self.render();self.worker.run_once();a=self.status(j)
        self.assertEqual(a["status"],"done",a)
        artifact=next((self.root/"media"/".studio-renders").rglob("render.mp4"))
        artifact.write_bytes(b"changed")
        self.assertEqual(self.c.post(P+"/approve",json={"revision":2,"render_job_id":j["jobId"]}).status_code,409)
    def test_no_cross_brand_asset(self):
        self.edit();j=self.render();self.worker.run_once();a=self.status(j)
        self.assertEqual(a["status"],"done",a)
        self.assertEqual(self.c.get("/api/v1/studio/brands/sevenhills/render-artifacts/"+a["assetId"]).status_code,404)
    def test_1080_export_existing_reel(self):
        # Explicit optional real uploaded video, with a short revised export; no copyrighted music added.
        real=os.environ.get("STUDIO_TEST_REAL_MP4")
        if not real:self.skipTest("real reel unavailable")
        f=self.folder.parent/"real";f.mkdir()
        shutil.copyfile(real,f/"reel.mp4")
        (f/"manifest.json").write_text(json.dumps({**self.manifest,"project_id":"real","title":"Existing MotionDozze reel"}))
        self.assertEqual(self.c.post(BR+"/imports",json={"folder":"real"}).status_code,200)
        r=self.c.post(BR+"/projects/real/frame-edits",json={"base_revision":1,"segments":[{"start":0,"end":15}]})
        self.assertEqual(r.status_code,200,r.text)
        j=self.c.post(BR+"/projects/real/renders",json={"revision":2,"idempotency_key":"real-export","profile":"1080p"}).json()
        self.worker.run_once();done=self.status(j)
        self.assertEqual(done["status"],"done",done)
        fpath=self.root/"real-verified.mp4";fpath.write_bytes(self.c.get(done["url"]).content)
        m=media_info(fpath);self.assertEqual((m["width"],m["height"]),(1080,1920));self.assertEqual(m["frames"],15)
if __name__=="__main__":unittest.main()
