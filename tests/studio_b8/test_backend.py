import base64
import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from app.studio.b8.studio_backend.app import create_app
from app.studio.b8.studio_backend.core import Settings

TOKEN="test-secret-very-long-for-dev-only"
ROOT="/api/v1/studio"
BR=ROOT+"/brands/motiondozze"
PID="reel-003"
P=BR+"/projects/"+PID

class BackendTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.folder=self.root/"media"/"motiondozze"/"reel-003"
        self.folder.mkdir(parents=True)
        # In the regular suite these are byte fixtures; the real reel has a separate optional integration test.
        (self.folder/"reel.mp4").write_bytes(b"test-video-bytes")
        (self.folder/"cover.png").write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aR5sAAAAASUVORK5CYII="))
        self.manifest={"version":1,"brand_id":"motiondozze","project_id":PID,"title":"Test reel","caption":"Original caption","assets":[{"id":"video","path":"reel.mp4","role":"original_video"},{"id":"cover","path":"cover.png","role":"cover"}]}
        self.write_manifest()
        self.settings=Settings(self.root/"media",self.root/"db/studio.sqlite3",TOKEN)
        self.client=TestClient(create_app(self.settings),headers={"Authorization":"Bearer "+TOKEN})
    def tearDown(self):
        self.client.close()
        self.temp.cleanup()
    def write_manifest(self):
        (self.folder/"manifest.json").write_text(json.dumps(self.manifest))
    def imp(self):
        return self.client.post(BR+"/imports",json={"folder":"reel-003"})
    def ok_import(self):
        r=self.imp(); self.assertEqual(r.status_code,200,r.text); return r.json()["project"]
    def timeline(self):
        return {"schema":4,"id":PID,"brandId":"motiondozze","name":"Test","kind":"video","revision":1,"fps":30,"width":1080,"height":1920,"aspect":"9:16","brief":"","caption":"","scenes":[{"id":"s","name":"Hook","duration":30,"background":"#000000","transition":{"type":"cut","frames":0},"camera":{"keyframes":[]}}],"tracks":[{"id":"t","type":"video"}],"clips":[{"id":"c","trackId":"t","track":"video","sceneId":"s","duration":30,"start":0,"assetId":"video","motionPath":{"points":[{"x":0,"y":0},{"x":50,"y":50}]}}],"renderDependencies":[],"licensing":[],"versions":[],"rendered":{},"updatedAt":"2026-12-26T00:00:00Z"}
    def test_health_and_auth(self):
        self.assertFalse(self.client.get(ROOT+"/health").json()["capabilities"]["cliExecution"])
        self.assertEqual(self.client.get(ROOT+"/health",headers={"Authorization":"Bearer wrong"}).status_code,401)
    def test_import_without_copy(self):
        original=(self.folder/"reel.mp4").stat()
        p=self.ok_import()
        self.assertEqual(p["revision"],1)
        self.assertEqual(p["importMode"],"flattened")
        self.assertEqual(p["timelineValidation"],"flattened_only")
        self.assertEqual(self.client.get(P+"/assets/video").content,b"test-video-bytes")
        self.assertEqual((self.folder/"reel.mp4").stat().st_ino,original.st_ino)
        self.assertEqual(len(list((self.root/"media").rglob("*.mp4"))),1)
    def test_byte_range(self):
        self.ok_import()
        r=self.client.get(P+"/assets/video",headers={"Range":"bytes=0-3"})
        self.assertEqual(r.status_code,206)
        self.assertEqual(r.content,b"test")
    def test_idempotent_import_preserves_edits(self):
        self.ok_import()
        self.client.patch(P,json={"base_revision":1,"caption":"New"})
        r=self.imp()
        self.assertFalse(r.json()["imported"])
        self.assertEqual(r.json()["project"]["caption"],"New")
    def test_conflicting_import(self):
        self.ok_import()
        self.manifest["title"]="Changed"; self.write_manifest()
        self.assertEqual(self.imp().status_code,409)
    def test_brand_isolation(self):
        self.ok_import()
        self.assertEqual(self.client.get(ROOT+"/brands/sevenhills/projects/"+PID).status_code,404)
        self.assertEqual(self.client.get(ROOT+"/brands/sevenhills/projects/"+PID+"/assets/video").status_code,404)
    def test_brand_scope(self):
        limited=TestClient(create_app(Settings(self.settings.media_root,self.settings.db_path,TOKEN,frozenset(["motiondozze"]))),headers={"Authorization":"Bearer "+TOKEN})
        self.assertEqual(limited.get(ROOT+"/brands/sevenhills/projects").status_code,404)
        self.assertEqual(len(limited.get(ROOT+"/brands").json()["brands"]),1)
    def test_path_traversal(self):
        self.manifest["assets"][0]["path"]="../reel.mp4"; self.write_manifest()
        self.assertEqual(self.imp().status_code,422)
    def test_absolute_path(self):
        self.manifest["assets"][0]["path"]=str(self.folder/"reel.mp4"); self.write_manifest()
        self.assertEqual(self.imp().status_code,422)
    def test_symlink(self):
        secret=self.root/"outside.mp4"; secret.write_bytes(b"secret")
        (self.folder/"link.mp4").symlink_to(secret)
        self.manifest["assets"][0]["path"]="link.mp4"; self.write_manifest()
        self.assertEqual(self.imp().status_code,422)
    def test_checksum_mismatch(self):
        self.manifest["assets"][0]["sha256"]="0"*64; self.write_manifest()
        self.assertEqual(self.imp().status_code,422)
    def test_caption_edit_keeps_original(self):
        self.ok_import()
        r=self.client.patch(P,json={"base_revision":1,"caption":"Updated"})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["revision"],2)
        self.assertEqual(self.client.get(P+"/render-plan").json()["action"],"reuse_original")
        self.assertEqual(self.client.post(P+"/approve",json={"revision":2}).status_code,200)
    def test_stale_revision(self):
        self.ok_import()
        self.client.patch(P,json={"base_revision":1,"caption":"New"})
        self.assertEqual(self.client.patch(P,json={"base_revision":1,"caption":"Old"}).status_code,409)
        self.assertEqual(self.client.post(P+"/approve",json={"revision":1}).status_code,409)
    def test_noop_no_revision(self):
        self.ok_import()
        r=self.client.patch(P,json={"base_revision":1,"caption":"Original caption"})
        self.assertEqual(r.json()["revision"],1)
    def test_v4_preserved(self):
        t=self.timeline()
        (self.folder/"project.json").write_text(json.dumps(t))
        self.manifest["native_project"]="project.json"; self.write_manifest()
        p=self.ok_import()
        self.assertEqual(p["timeline"],t)
        self.assertEqual(p["timelineValidation"],"v4_structural_only")
        t["scenes"][0]["duration"]=60
        r=self.client.patch(P,json={"base_revision":1,"timeline":t})
        self.assertEqual(r.status_code,200,r.text)
        self.assertTrue(r.json()["renderRequired"])
        self.assertEqual(self.client.post(P+"/approve",json={"revision":2}).status_code,409)
    def test_missing_native_asset(self):
        t=self.timeline(); t["clips"][0]["assetId"]="missing"
        (self.folder/"project.json").write_text(json.dumps(t))
        self.manifest["native_project"]="project.json"; self.write_manifest()
        self.assertEqual(self.imp().status_code,422)
    def test_asset_mutation_blocks_approval(self):
        self.ok_import()
        (self.folder/"reel.mp4").write_bytes(b"test-video-tytes")
        self.assertEqual(self.client.post(P+"/approve",json={"revision":1}).status_code,409)
        self.assertEqual(self.client.get(P+"/assets/video").status_code,409)
    def test_approval_idempotent(self):
        self.ok_import()
        a=self.client.post(P+"/approve",json={"revision":1}).json()
        b=self.client.post(P+"/approve",json={"revision":1}).json()
        self.assertEqual(a["approvalId"],b["approvalId"])
        self.assertFalse(a["published"])
    def test_creative_job_honestly_blocked_and_replay(self):
        req={"topic":"Why can't I lift heavier?","idempotency_key":"unique-key"}
        j=self.client.post(BR+"/creative/jobs",json=req)
        self.assertEqual(j.status_code,202)
        j=j.json(); self.assertEqual(j["status"],"blocked"); self.assertFalse(j["executionStarted"])
        self.assertEqual(self.client.post(BR+"/creative/jobs",json=req).json()["jobId"],j["jobId"])
        self.assertEqual(self.client.post(BR+"/creative/jobs",json={**req,"topic":"Different"}).status_code,409)
        path=BR+"/creative/jobs/"+j["jobId"]+"/events"
        r=self.client.get(path)
        self.assertIn("event: blocked",r.text)
        seq=r.text.splitlines()[0].split(": ")[1]
        self.assertEqual(self.client.get(path,headers={"Last-Event-ID":seq}).text,"")
        self.assertEqual(self.client.get(ROOT+"/brands/sevenhills/creative/jobs/"+j["jobId"]).status_code,404)
    def test_storage_read_only(self):
        self.ok_import()
        r=self.client.get(ROOT+"/storage").json()
        self.assertGreater(r["registeredAssetBytes"],0)
        self.assertFalse(r["cleanupAvailable"])
        self.assertTrue((self.folder/"reel.mp4").exists())
    def test_persistence_restart(self):
        self.ok_import()
        self.client.patch(P,json={"base_revision":1,"caption":"Persisted"})
        restart=TestClient(create_app(self.settings),headers={"Authorization":"Bearer "+TOKEN})
        self.assertEqual(restart.get(P).json()["caption"],"Persisted")
        restart.close()
    @unittest.skipUnless(os.environ.get("STUDIO_TEST_REAL_MP4"),"real reel not supplied")
    def test_real_reel_import_range_approve(self):
        # Validate using user-supplied footage in a disposable test root only.
        src=Path(os.environ["STUDIO_TEST_REAL_MP4"])
        shutil.copyfile(src,self.folder/"reel.mp4")
        self.ok_import()
        data=self.client.get(P+"/assets/video",headers={"Range":"bytes=0-4095"})
        self.assertEqual(data.status_code,206)
        with src.open("rb") as f: self.assertEqual(data.content, f.read(4096))
        self.assertEqual(self.client.post(P+"/approve",json={"revision":1}).status_code,200)

if __name__=="__main__": unittest.main()
