"""FastAPI B1 endpoints. This module never invokes an external AI or publishes media."""
from __future__ import annotations
import hmac
import json
import shutil
import uuid
from pathlib import Path
from typing import Annotated
from fastapi import FastAPI, Depends, Header, Path as ApiPath
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, RedirectResponse
from pydantic import ValidationError
from .core import *
from .importer import import_folder as register_folder
from .gateway import Gateway, RunnerConfig, TERMINAL
from .providers import ProviderService, ProviderConfig, VoiceRequest, VisualRequest, ProviderApproval
from .rendering import RenderService, RenderConfig, FrameEdit, RenderRequest
from .publishing import Publishing, PublishConfig, ScheduleRequest
from .analytics import Analytics, AnalyticsConfig, ReportRequest
from .retention import Retention, CleanupConfig, Policy
from .instagram import Instagram, InstagramConfig, Start, Confirm

PREFIX="/api/v1/studio"
Id=Annotated[str,ApiPath(pattern=IDENT)]

def create_app(settings: Settings | None=None, runner: RunnerConfig | None=None, provider_config: ProviderConfig | None=None, render_config: RenderConfig | None=None, publish_config: PublishConfig | None=None, analytics_config: AnalyticsConfig | None=None, cleanup_config: CleanupConfig | None=None, instagram_config: InstagramConfig | None=None, instagram_meta=None, authorization_dependency=None) -> FastAPI:
    settings=settings or Settings.from_env()
    store=Store(settings)
    gateway=Gateway(store,runner or RunnerConfig.from_env())
    providers=ProviderService(store,provider_config)
    renders=RenderService(store,render_config)
    publishing=Publishing(store,publish_config)
    instagram=Instagram(store,publishing,instagram_config,instagram_meta)
    analytics=Analytics(store,publishing,analytics_config)
    retention=Retention(store,publishing,cleanup_config)
    app=FastAPI(title="Spasta Studio backend — B8 development",version="0.8.0", description="Development-only local API. External bridges and cleanup are opt-in; production authentication and server integration are not connected.")
    app.state.store=store
    app.state.gateway=gateway
    app.state.providers=providers
    app.state.renders=renders
    app.state.publishing=publishing
    app.state.instagram=instagram
    app.state.analytics=analytics
    app.state.retention=retention
    if settings.app_origin:
        app.add_middleware(CORSMiddleware,allow_origins=[settings.app_origin],allow_credentials=False,allow_methods=["GET","POST","PATCH"],allow_headers=["Authorization","Content-Type","Last-Event-ID"])

    def authorize(authorization: str | None=Header(default=None)):
        expected="Bearer "+settings.token
        if not authorization or not hmac.compare_digest(authorization,expected):
            fail(401,"unauthorized","A valid development bearer token is required.")
    def brand_check(brand: str):
        if brand not in BRANDS or brand not in settings.brands:
            fail(404,"brand_not_found","Brand is unavailable.")
    protected=[Depends(authorization_dependency or authorize)]
    @app.get(PREFIX+"/health",dependencies=protected)
    def health():
        return {"status":"ok","environment":"development","database":"sqlite-dev","capabilities":{"projectImport":True,"assetStreaming":True,"revisions":True,"originalVideoApproval":True,"cliExecution":gateway.available,"voiceProvider":providers.config.available("voice"),"imageProvider":providers.config.available("image"),"providerApprovalRequired":True,"remoteRendering":False,"localFrameRendering":renders.cfg.available,"publishing":publishing.available,"instagramOAuth":instagram.cfg.available,"instagramDirectPublishing":instagram.cfg.can_publish,"analytics":analytics.cfg.available,"weeklyReports":True,"cleanupExecution":retention.enabled(),"cleanupPreview":True,"productionAuth":False},"storage":"configured-root","warnings":["Development authentication only.","Schema v4 receives structural checks, not full editor runtime validation."]}
    @app.get(PREFIX+"/brands",dependencies=protected)
    def brands():
        return {"brands":[{"id":k,"name":v} for k,v in BRANDS.items() if k in settings.brands]}
    @app.get(PREFIX+"/brands/{brand}/projects",dependencies=protected)
    def projects(brand:str):
        brand_check(brand)
        with store.tx() as db:
            return {"projects":[store.public_project(db,p) for p in db.execute("SELECT * FROM projects WHERE brand=? ORDER BY created_at DESC",(brand,))]}
    @app.post(PREFIX+"/brands/{brand}/imports",dependencies=protected)
    def import_folder(brand:str,req:ImportRequest):
        brand_check(brand)
        return register_folder(store,brand,req.folder)
    @app.get(PREFIX+"/brands/{brand}/projects/{pid}",dependencies=protected)
    def get_project(brand:str,pid:Id):
        brand_check(brand)
        with store.tx() as db: return store.public_project(db,store.project(db,brand,pid))
    @app.get(PREFIX+"/brands/{brand}/projects/{pid}/assets/{aid}",dependencies=protected)
    def asset(brand:str,pid:Id,aid:Id):
        brand_check(brand)
        with store.tx() as db:
            p=store.project(db,brand,pid)
            a=db.execute("SELECT * FROM assets WHERE brand=? AND project_id=? AND id=?",(brand,pid,aid)).fetchone()
            if not a: fail(404,"asset_not_found","Asset not found.")
            if a["role"]=="original_video":store.require_active(db,brand,pid)
            path=store.verify_asset(p,a)
            mime=MEDIA_TYPES.get(path.suffix.lower(),"application/octet-stream")
            # Source files, HTML and unknown formats are downloads only, never executable content.
            return FileResponse(path,media_type=mime,filename=path.name,content_disposition_type="inline" if mime!="application/octet-stream" else "attachment",headers={"X-Content-Type-Options":"nosniff","Cache-Control":"private, no-store","Content-Security-Policy":"sandbox"})
    @app.get(PREFIX+"/brands/{brand}/projects/{pid}/revisions",dependencies=protected)
    def revisions(brand:str,pid:Id):
        brand_check(brand)
        with store.tx() as db:
            store.project(db,brand,pid)
            return {"revisions":[dict(x) for x in db.execute("SELECT number,content_hash,created_at FROM revisions WHERE brand=? AND project_id=? ORDER BY number DESC",(brand,pid))]}
    @app.patch(PREFIX+"/brands/{brand}/projects/{pid}",dependencies=protected)
    def patch(brand:str,pid:Id,req:RevisionRequest):
        brand_check(brand)
        with store.tx(write=True) as db:
            p=store.project(db,brand,pid)
            store.require_active(db,brand,pid)
            if p["current_revision"]!=req.base_revision:
                fail(409,"revision_conflict","Project was modified. Reload the current revision.")
            rev=store.revision(db,brand,pid,req.base_revision)
            doc=json.loads(rev["doc"])
            aset=store.assets(db,brand,pid)
            if req.caption is not None: doc["caption"]=req.caption
            if req.cover_asset_id is not None:
                candidate=next((x for x in aset if x["id"]==req.cover_asset_id),None)
                if not candidate or Path(candidate["path"]).suffix.lower() not in (".jpg",".jpeg",".png",".webp"):
                    fail(422,"invalid_cover","Cover must be a registered image from this project.")
                doc["coverAssetId"]=req.cover_asset_id
            if req.timeline is not None:
                try: doc["timelineValidation"]=validate_timeline(req.timeline,brand,pid,{x["id"] for x in aset})
                except (TypeError,AttributeError,KeyError,ValueError): fail(422,"invalid_timeline","Timeline contains malformed values.")
                doc["timeline"]=req.timeline
                doc["frameEdit"]=None
                # Conservative until exact renderer hash / scene diff adapter is available.
                doc["renderRequired"]=hash_obj(req.timeline)!=doc["originalTimelineHash"]
            if stable(doc)==rev["doc"]:
                return store.public_project(db,p)
            n=req.base_revision+1
            h=hash_obj({"doc":doc,"assets":[[a["id"],a["sha256"]] for a in aset]})
            db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?)",(brand,pid,n,stable(doc),h,now()))
            db.execute("UPDATE projects SET current_revision=? WHERE brand=? AND id=?",(n,brand,pid))
            return store.public_project(db,store.project(db,brand,pid))
    @app.get(PREFIX+"/brands/{brand}/projects/{pid}/render-plan",dependencies=protected)
    def render_plan(brand:str,pid:Id):
        return renders.plan(brand,pid)
    @app.post(PREFIX+"/brands/{brand}/projects/{pid}/frame-edits",dependencies=protected)
    def frame_edit(brand:str,pid:Id,req:FrameEdit):
        return renders.frame_edit(brand,pid,req)
    @app.post(PREFIX+"/brands/{brand}/projects/{pid}/renders",dependencies=protected,status_code=202)
    def submit_render(brand:str,pid:Id,req:RenderRequest):
        return renders.submit(brand,pid,req)
    @app.get(PREFIX+"/brands/{brand}/render-jobs/{jid}",dependencies=protected)
    def get_render_job(brand:str,jid:Id):
        return renders.get(brand,jid)
    @app.post(PREFIX+"/brands/{brand}/render-jobs/{jid}/cancel",dependencies=protected)
    def cancel_render_job(brand:str,jid:Id):
        return renders.cancel(brand,jid)
    @app.get(PREFIX+"/brands/{brand}/render-artifacts/{aid}",dependencies=protected)
    def render_artifact(brand:str,aid:Id):
        renders.brand(brand)
        with store.tx() as db:
            a=db.execute("SELECT * FROM render_artifacts WHERE brand=? AND id=?",(brand,aid)).fetchone()
            if not a:fail(404,"asset_not_found","Render artifact unavailable.")
            store.require_active(db,brand,a["project_id"])
            path=renders.artifact_path(a)
            return FileResponse(path,media_type="video/mp4",filename="reel.mp4",content_disposition_type="inline",headers={"X-Content-Type-Options":"nosniff","Cache-Control":"private, no-store"})
    @app.post(PREFIX+"/brands/{brand}/projects/{pid}/approve",dependencies=protected)
    def approve(brand:str,pid:Id,req:ApproveRequest):
        brand_check(brand)
        with store.tx(write=True) as db:
            p=store.project(db,brand,pid)
            store.require_active(db,brand,pid)
            if p["current_revision"]!=req.revision: fail(409,"revision_conflict","Approve the current revision.")
            rev=store.revision(db,brand,pid,req.revision); doc=json.loads(rev["doc"])
            artifact=None
            if doc["renderRequired"]:
                artifact=renders.approval_artifact(db,brand,pid,req.revision,req.render_job_id)
            elif req.render_job_id:
                fail(409,"unexpected_render","Unchanged video should use original MP4.")
            approval_hash=rev["content_hash"] if not artifact else hash_obj({"revisionHash":rev["content_hash"],"renderSha256":artifact["sha256"]})
            for a in store.assets(db,brand,pid):
                if a["id"] in (doc["originalVideoAssetId"],doc["coverAssetId"]):
                    store.verify_asset(p,a)
            same=db.execute("SELECT id FROM approvals WHERE brand=? AND project_id=? AND revision=? AND content_hash=?",(brand,pid,req.revision,approval_hash)).fetchone()
            aid=same["id"] if same else str(uuid.uuid4())
            if not same:
                db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?)",(aid,brand,pid,req.revision,approval_hash,now()))
                if artifact:db.execute("INSERT INTO render_approval_artifacts VALUES(?,?,?,?)",(aid,req.render_job_id,artifact["id"],artifact["sha256"]))
            return {"approvalId":aid,"revision":req.revision,"contentHash":approval_hash,"videoAssetId":artifact["id"] if artifact else doc["originalVideoAssetId"],"coverAssetId":doc["coverAssetId"],"renderJobId":req.render_job_id,"published":False}
    @app.post(PREFIX+"/brands/{brand}/creative/jobs",dependencies=protected,status_code=202)
    def creative_job(brand:str,req:CreativeRequest):
        brand_check(brand)
        return gateway.submit(brand,req)
    @app.get(PREFIX+"/brands/{brand}/creative/jobs/{job_id}",dependencies=protected)
    def get_job(brand:str,job_id:Id):
        brand_check(brand)
        return gateway.get(brand,job_id)
    @app.post(PREFIX+"/brands/{brand}/creative/jobs/{job_id}/cancel",dependencies=protected)
    def cancel_job(brand:str,job_id:Id):
        brand_check(brand)
        return gateway.cancel(brand,job_id)
    @app.get(PREFIX+"/brands/{brand}/creative/jobs/{job_id}/events",dependencies=protected)
    def job_events(brand:str,job_id:Id,last_event_id:Annotated[str|None,Header(alias="Last-Event-ID")]=None):
        brand_check(brand)
        try: cursor=max(0,int(last_event_id or "0"))
        except ValueError: fail(422,"invalid_cursor","Last-Event-ID must be an integer.")
        gateway.get(brand,job_id)
        return StreamingResponse(gateway.event_stream(brand,job_id,cursor),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})
    @app.post(PREFIX+"/brands/{brand}/providers/voice/requests",dependencies=protected,status_code=202)
    def request_voice(brand:str,req:VoiceRequest):
        return providers.request(brand,"voice",req)
    @app.post(PREFIX+"/brands/{brand}/providers/image/requests",dependencies=protected,status_code=202)
    def request_image(brand:str,req:VisualRequest):
        return providers.request(brand,"image",req)
    @app.post(PREFIX+"/brands/{brand}/providers/jobs/{jid}/approve",dependencies=protected)
    def approve_provider(brand:str,jid:Id,req:ProviderApproval):
        # Human-facing approval endpoint. Never expose it as an MCP tool.
        return providers.approve(brand,jid,req)
    @app.get(PREFIX+"/brands/{brand}/providers/jobs/{jid}",dependencies=protected)
    def provider_job(brand:str,jid:Id):
        return providers.get(brand,jid)
    @app.get(PREFIX+"/brands/{brand}/providers/jobs/{jid}/events",dependencies=protected)
    def provider_events(brand:str,jid:Id):
        return providers.events(brand,jid)
    @app.get(PREFIX+"/brands/{brand}/generated-assets",dependencies=protected)
    def generated_assets(brand:str):
        return providers.assets(brand)
    @app.get(PREFIX+"/brands/{brand}/generated-assets/{aid}",dependencies=protected)
    def generated_asset(brand:str,aid:Id):
        providers.brand_check(brand)
        with store.tx() as db:
            asset=providers.asset_row(db,brand,aid)
            path=providers.asset_path(asset)
            return FileResponse(path,media_type=asset["mime"],filename=path.name,content_disposition_type="inline",headers={"X-Content-Type-Options":"nosniff","Cache-Control":"private, no-store"})
    @app.get(PREFIX+"/brands/{brand}/providers/usage",dependencies=protected)
    def provider_usage(brand:str):
        return providers.usage(brand)
    @app.post(PREFIX+"/brands/{brand}/oauth/instagram/start",dependencies=protected)
    def instagram_start(brand:str,req:Start):return instagram.start(brand,req)
    @app.get(PREFIX+"/oauth/instagram/callback")
    def instagram_callback(state:str="",code:str|None=None,error:str|None=None):
        # Fixed redirect; provider callback cannot use the Studio bearer header.
        return RedirectResponse(instagram.callback(state,code,error),status_code=303,headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
    @app.get(PREFIX+"/brands/{brand}/oauth/instagram/candidates",dependencies=protected)
    def instagram_candidates(brand:str):return instagram.candidates(brand)
    @app.post(PREFIX+"/brands/{brand}/oauth/instagram/confirm",dependencies=protected)
    def instagram_confirm(brand:str,req:Confirm):return instagram.confirm(brand,req)
    @app.post(PREFIX+"/brands/{brand}/oauth/instagram/candidates/{cid}/discard",dependencies=protected)
    def instagram_discard(brand:str,cid:Id):return instagram.discard(brand,cid)
    @app.post(PREFIX+"/brands/{brand}/accounts/{aid}/disconnect-instagram",dependencies=protected)
    def instagram_disconnect(brand:str,aid:Id):return instagram.disconnect(brand,aid)
    @app.api_route(PREFIX+"/oauth/instagram/media/{secret}",methods=["GET","HEAD"],include_in_schema=False)
    def instagram_media(secret:str):
        path=instagram.media(secret)
        return FileResponse(path,media_type=MEDIA_TYPES.get(path.suffix.lower(),"application/octet-stream"),headers={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer"})
    @app.get(PREFIX+"/brands/{brand}/accounts",dependencies=protected)
    def social_accounts(brand:str):return publishing.accounts(brand)
    @app.get(PREFIX+"/brands/{brand}/publications",dependencies=protected)
    def publications(brand:str):return publishing.list(brand)
    @app.post(PREFIX+"/brands/{brand}/publications",dependencies=protected,status_code=202)
    def schedule_publication(brand:str,req:ScheduleRequest):return publishing.schedule(brand,req)
    @app.get(PREFIX+"/brands/{brand}/publication-targets/{tid}",dependencies=protected)
    def publication_target(brand:str,tid:Id):return publishing.get(brand,tid)
    @app.post(PREFIX+"/brands/{brand}/publication-targets/{tid}/cancel",dependencies=protected)
    def cancel_publication(brand:str,tid:Id):return publishing.cancel(brand,tid)
    @app.post(PREFIX+"/brands/{brand}/publication-targets/{tid}/retry",dependencies=protected)
    def retry_publication(brand:str,tid:Id):return publishing.retry(brand,tid)
    @app.get(PREFIX+"/brands/{brand}/calendar",dependencies=protected)
    def calendar(brand:str):return publishing.calendar(brand)
    @app.get(PREFIX+"/brands/{brand}/calendar/outbox",dependencies=protected)
    def calendar_outbox(brand:str):return publishing.outbox(brand)
    @app.post(PREFIX+"/brands/{brand}/calendar/outbox/{seq}/ack",dependencies=protected)
    def calendar_ack(brand:str,seq:int):return publishing.ack_calendar(brand,seq)
    @app.get(PREFIX+"/brands/{brand}/analytics/targets/{tid}",dependencies=protected)
    def metrics(brand:str,tid:Id):return analytics.snapshots(brand,tid)
    @app.post(PREFIX+"/brands/{brand}/analytics/reports",dependencies=protected)
    def weekly_report(brand:str,req:ReportRequest):return analytics.report(brand,req)
    @app.get(PREFIX+"/brands/{brand}/analytics/reports",dependencies=protected)
    def reports(brand:str):return analytics.reports(brand)
    @app.get(PREFIX+"/brands/{brand}/analytics/reports/{rid}",dependencies=protected)
    def saved_report(brand:str,rid:Id):return analytics.get_report(brand,rid)
    @app.get(PREFIX+"/brands/{brand}/projects/{pid}/retention",dependencies=protected)
    def retention_preview(brand:str,pid:Id):return retention.preview(brand,pid)
    @app.patch(PREFIX+"/brands/{brand}/projects/{pid}/retention",dependencies=protected)
    def retention_policy(brand:str,pid:Id,req:Policy):return retention.set_policy(brand,pid,req)
    @app.post(PREFIX+"/brands/{brand}/projects/{pid}/retention/plans",dependencies=protected)
    def retention_plan(brand:str,pid:Id):return retention.create_plan(brand,pid)
    @app.get(PREFIX+"/brands/{brand}/projects/{pid}/retention/plans",dependencies=protected)
    def retention_plans(brand:str,pid:Id):return retention.list_plans(brand,pid)
    @app.get(PREFIX+"/storage",dependencies=protected)
    def storage():
        stat=shutil.disk_usage(settings.media_root)
        with store.tx() as db:
            tracked=db.execute("SELECT COALESCE(SUM(bytes),0) FROM assets WHERE brand IN ("+ ",".join("?" for _ in settings.brands)+")",tuple(settings.brands)).fetchone()[0]
        with store.tx() as db:
            pids=[(p["brand"],p["id"]) for p in db.execute("SELECT brand,id FROM projects") if p["brand"] in settings.brands]
            quarantined=db.execute("SELECT COALESCE(SUM(bytes),0) FROM retention_items WHERE status='quarantined' AND brand IN ("+",".join("?" for _ in settings.brands)+")",tuple(settings.brands)).fetchone()[0]
            purged=db.execute("SELECT COALESCE(SUM(bytes),0) FROM retention_items WHERE status='purged' AND brand IN ("+",".join("?" for _ in settings.brands)+")",tuple(settings.brands)).fetchone()[0]
        eligible=sum(retention.estimate(b,p) for b,p in pids)
        return {"quarantinedBytes":quarantined,"historicalPurgedBytes":purged,"capacityBytes":stat.total,"freeBytes":stat.free,"usedBytes":stat.used,"registeredAssetBytes":tracked,"cleanupAvailable":retention.enabled(),"cleanupEligibleBytes":eligible,"cleanupEligibleBytesEstimated":True,"reason":"Operator-only quarantine and purge; no automatic deletion."}
    return app
