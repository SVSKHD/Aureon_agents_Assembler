import asyncio,base64,io,json,shutil,tempfile,unittest,wave
from pathlib import Path
import httpx
from PIL import Image
from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session
from app.studio.b8.studio_backend.app import create_app
from app.studio.b8.studio_backend.core import Settings
from app.studio.b8.studio_backend.gateway import RunnerConfig
from app.studio.b8.studio_backend.providers import ProviderConfig,ProviderWorker,HttpBridge
from app.studio.b8.studio_backend.mcp_server import StudioMCP

TOKEN="local-test-token-more-than-24-char"
BR="/api/v1/studio/brands/motiondozze"
OTHER="/api/v1/studio/brands/sevenhills"

def silent_wav():
    f=io.BytesIO()
    with wave.open(f,"wb") as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000);w.writeframes(b"\x00\x00"*8000)
    return f.getvalue()

def plain_png(size=(1024,1536)):
    f=io.BytesIO();Image.new("RGB",size,(12,16,22)).save(f,format="PNG");return f.getvalue()

needs_ffprobe=unittest.skipUnless(shutil.which("ffprobe"),"ffprobe required")

class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.settings=Settings(self.root/"media",self.root/"db.sqlite",TOKEN)
        self.cfg=ProviderConfig("http://127.0.0.1:8999/internal/provider","local-fake-provider-secret-123456",True,True,"voice-test-v1","image-test-v1",5)
        self.app=create_app(self.settings,RunnerConfig(),self.cfg)
        self.service=self.app.state.providers
        self.client=TestClient(self.app,headers={"Authorization":"Bearer "+TOKEN})
        self.calls=[];self.failure=None
        self.bridge=HttpBridge(self.cfg,httpx.MockTransport(self.handle))
        self.worker=ProviderWorker(self.service,self.bridge)
    def tearDown(self):
        self.client.close();self.tmp.cleanup()
    def handle(self,req):
        payload=json.loads(req.content);self.calls.append(payload)
        self.assertEqual(req.headers["idempotency-key"],payload["jobId"])
        self.assertTrue(payload["budgetEnforcementRequired"])
        if self.failure=="timeout":raise httpx.ReadTimeout("synthetic timeout")
        image=payload["kind"]=="image"
        data=plain_png() if image else silent_wav()
        if self.failure=="badimage":data=plain_png((32,32))
        if self.failure=="badbytes":data=b"not-media"
        result={"providerRequestId":"fixture-result","budgetEnforced":self.failure!="budget","mime":"image/png" if image else "audio/wav",
                "dataBase64":base64.b64encode(data).decode(),"usage":{"costUsd":0.01,"images":1 if image else 0,"characters":len(payload["input"].get("text",""))}}
        if self.failure=="overbudget":result["usage"]["costUsd"]=99
        if self.failure=="unknownusage":result.pop("usage")
        if self.failure=="redirect":return httpx.Response(307,headers={"Location":"http://169.254.169.254/"})
        return httpx.Response(200,json=result)
    def voice(self,key="voice-key",**kw):
        payload={"text":"Lift smarter","voice_id":"Marcus","language":"en","format":"wav","idempotency_key":key,**kw}
        r=self.client.post(BR+"/providers/voice/requests",json=payload);self.assertEqual(r.status_code,202,r.text);return r.json()
    def image(self,key="image-key",**kw):
        r=self.client.post(BR+"/providers/image/requests",json={"prompt":"Original educational visual fixture","idempotency_key":key,**kw})
        self.assertEqual(r.status_code,202,r.text);return r.json()
    def approve(self,j,cost=.1):
        r=self.client.post(BR+"/providers/jobs/"+j["jobId"]+"/approve",json={"confirm_provider_call":True,"max_cost_usd":cost,"max_characters":200})
        self.assertEqual(r.status_code,200,r.text);return r.json()
    def status(self,j):
        return self.client.get(BR+"/providers/jobs/"+j["jobId"]).json()
    def run_voice(self):
        j=self.voice();self.approve(j);self.assertTrue(self.worker.run_once());r=self.status(j);self.assertEqual(r["status"],"done",r);return r
    def test_no_provider_without_approval(self):
        j=self.voice();self.assertEqual(j["status"],"awaiting_approval")
        self.assertFalse(self.worker.run_once());self.assertEqual(self.calls,[])
    @needs_ffprobe
    def test_voice_and_cache(self):
        j=self.run_voice()
        a=self.client.get(BR+"/generated-assets/"+j["assetId"]);self.assertEqual(a.content,silent_wav())
        j2=self.voice("different-key");self.assertTrue(j2["cacheHit"]);self.assertEqual(j2["assetId"],j["assetId"])
        self.assertFalse(self.worker.run_once());self.assertEqual(len(self.calls),1)
        usage=self.client.get(BR+"/providers/usage").json()
        self.assertEqual(usage["cacheHits"],1);self.assertEqual(usage["knownCharacters"],len("Lift smarter"))
    def test_same_key_conflict(self):
        self.voice()
        r=self.client.post(BR+"/providers/voice/requests",json={"text":"Changed","voice_id":"Marcus","language":"en","format":"wav","idempotency_key":"voice-key"})
        self.assertEqual(r.status_code,409)
    @needs_ffprobe
    def test_cache_setting_change(self):
        j=self.run_voice();j2=self.voice("different-key",pronunciations={"lift":"lifting"},speed=.9)
        self.assertFalse(j2["cacheHit"]);self.assertNotEqual(j2["jobId"],j["jobId"])
    @needs_ffprobe
    def test_brand_isolation(self):
        j=self.run_voice()
        self.assertEqual(self.client.get(OTHER+"/generated-assets/"+j["assetId"]).status_code,404)
        self.assertEqual(self.client.get(OTHER+"/providers/jobs/"+j["jobId"]).status_code,404)
        r=self.client.post(OTHER+"/providers/voice/requests",json={"text":"Lift smarter","voice_id":"Marcus","language":"en","format":"wav","idempotency_key":"voice-key"}).json()
        self.assertFalse(r["cacheHit"]);self.assertNotEqual(r["jobId"],j["jobId"])
    def test_image_validation_and_cache(self):
        j=self.image();self.approve(j);self.worker.run_once();r=self.status(j)
        self.assertEqual(r["status"],"done",r)
        self.assertEqual(self.client.get(BR+"/generated-assets/"+r["assetId"]).content,plain_png())
        self.assertTrue(self.image("another-image-key")["cacheHit"])
        self.assertEqual(len(self.calls),1)
    def test_image_dimensions_mismatch(self):
        self.failure="badimage";j=self.image();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"needs_review")
        self.assertEqual(self.client.get(BR+"/generated-assets").json()["assets"],[])
    def test_bad_media(self):
        self.failure="badbytes";j=self.voice();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"needs_review")
    def test_uncertain_provider_never_retries(self):
        self.failure="timeout";j=self.voice();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"needs_review")
        self.assertEqual(self.voice("different-key")["jobId"],j["jobId"])
        self.assertFalse(self.worker.run_once());self.assertEqual(len(self.calls),1)
    def test_no_redirect(self):
        self.failure="redirect";j=self.voice();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"needs_review");self.assertEqual(len(self.calls),1)
    def test_budget_assertion_required(self):
        self.failure="budget";j=self.voice();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"needs_review")
    def test_overbudget_report_not_hidden(self):
        self.failure="overbudget";j=self.voice();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"needs_review")
        self.assertEqual(self.client.get(BR+"/providers/usage").json()["knownCostUsd"],99)
    @needs_ffprobe
    def test_unknown_cost_not_reported_as_free(self):
        self.failure="unknownusage";j=self.voice();self.approve(j);self.worker.run_once()
        self.assertEqual(self.status(j)["status"],"done")
        self.assertEqual(self.client.get(BR+"/providers/usage").json()["unknownCostJobs"],1)
    def test_character_budget(self):
        j=self.voice()
        r=self.client.post(BR+"/providers/jobs/"+j["jobId"]+"/approve",json={"confirm_provider_call":True,"max_cost_usd":0,"max_characters":1})
        self.assertEqual(r.status_code,422);self.assertEqual(self.calls,[])
    @needs_ffprobe
    def test_disabled_and_cache_available(self):
        self.run_voice()
        disabled=create_app(self.settings,RunnerConfig(),ProviderConfig(voice_version="voice-test-v1",image_model="image-test-v1"))
        c=TestClient(disabled,headers={"Authorization":"Bearer "+TOKEN})
        a=c.post(BR+"/providers/voice/requests",json={"text":"Lift smarter","voice_id":"Marcus","language":"en","format":"wav","idempotency_key":"cached-in-disabled"}).json()
        self.assertTrue(a["cacheHit"])
        b=c.post(BR+"/providers/voice/requests",json={"text":"New","voice_id":"Marcus","language":"en","format":"wav","idempotency_key":"blocked-key"}).json()
        self.assertEqual(b["status"],"blocked")
    @needs_ffprobe
    def test_attach_only_active_job(self):
        a=self.run_voice()["assetId"]
        g=self.app.state.gateway
        launcher=self.root/"test-launcher"
        launcher.write_text("#!/bin/sh\nexit 0\n");launcher.chmod(0o700)
        from app.studio.b8.studio_backend.gateway import Gateway
        from app.studio.b8.studio_backend.core import CreativeRequest
        g=Gateway(self.service.store,RunnerConfig(launcher,True,"subscription-confirmed"))
        job=g.submit("motiondozze",CreativeRequest(topic="test",outputs=["video"],idempotency_key="active-job"))
        g.claim("fixture-worker");g.permit_start("motiondozze",job["jobId"],"fixture-worker")
        out=self.settings.media_root/".studio-staging"/job["jobId"]/"output"
        out.mkdir(parents=True)
        attached=self.service.stage_asset("motiondozze",job["jobId"],a)
        self.assertEqual((out/attached["relativePath"]).read_bytes(),silent_wav())
        self.assertEqual(self.service.stage_asset("motiondozze",job["jobId"],a),attached)
        g.cancel("motiondozze",job["jobId"])
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):self.service.stage_asset("motiondozze",job["jobId"],a)
    def test_real_mcp_protocol(self):
        async def trial():
            m=StudioMCP(self.service.store,"motiondozze",self.service,self.app.state.gateway,allow_requests=True)
            async with create_connected_server_and_client_session(m.server) as session:
                tools={t.name for t in (await session.list_tools()).tools}
                self.assertIn("studio_request_voice_asset",tools)
                self.assertNotIn("studio_approve_provider",tools)
                result=await session.call_tool("studio_list_brands",{"brandId":"motiondozze"})
                self.assertFalse(result.isError);self.assertEqual(result.structuredContent["brands"][0]["id"],"motiondozze")
                forbidden=await session.call_tool("studio_list_brands",{"brandId":"sevenhills"})
                self.assertTrue(forbidden.isError)
                out=await session.call_tool("studio_request_voice_asset",{"brandId":"motiondozze","text":"MCP narration","voice_id":"Marcus","language":"en","format":"wav","idempotency_key":"mcp-voice-001"})
                self.assertFalse(out.isError,out.content);self.assertEqual(out.structuredContent["status"],"awaiting_approval")
        asyncio.run(trial())
        self.assertEqual(len(self.calls),0)
    def test_mcp_default_read_only(self):
        m=StudioMCP(self.service.store,"motiondozze",self.service,self.app.state.gateway)
        self.assertNotIn("studio_request_voice_asset",{x.name for x in m.tools()})
        self.assertNotIn("studio_attach_generated_asset",{x.name for x in m.tools()})
    def test_http_bridge_https_or_loopback_only(self):
        self.assertFalse(ProviderConfig("http://example.com/provider","t"*24,True,True,"v","i").available("voice"))
        self.assertFalse(ProviderConfig("http://127.0.0.1:8999/provider?secret=1","t"*24,True,True,"v","i").available("voice"))
if __name__=="__main__":unittest.main()
