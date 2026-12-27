"""Brand-bound Studio MCP server (stdio); development reference, never mount backend DB in an untrusted CLI container."""
from __future__ import annotations
import asyncio,json,os,re
from typing import Literal
import anyio
from fastapi import HTTPException
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp import types
from pydantic import Field, ValidationError
from .core import *
from .gateway import Gateway,RunnerConfig
from .providers import ProviderService,ProviderConfig,VoiceRequest,VisualRequest

ARCHIVED={x["name"]:x for x in json.loads((BASE/"contracts/mcp-tools.json").read_text())}
LEGACY_ACTIVE={"studio_list_brands","studio_list_projects","studio_get_project"}
class BrandInput(Strict):
    brandId:str=Field(pattern=FOLDER)
class VoiceInput(VoiceRequest):
    brandId:str=Field(pattern=FOLDER)
class VisualInput(VisualRequest):
    brandId:str=Field(pattern=FOLDER)
class JobInput(BrandInput):
    jobId:str=Field(pattern=IDENT)
class AssetAttachInput(BrandInput):
    assetId:str=Field(pattern=IDENT)
class AssetQueryInput(BrandInput):
    query:str=Field(default="",max_length=200)

NEW={
    "studio_get_capabilities":("List implemented MCP operations and explicitly unavailable archived contracts.",BrandInput),
    "studio_list_generated_assets":("List cached generated assets in the current brand. Does not generate anything.",AssetQueryInput),
    "studio_request_voice_asset":("Cache-first narration request. A cache miss awaits human approval; never directly invokes a paid provider.",VoiceInput),
    "studio_request_image_asset":("Cache-first visual request. A cache miss awaits human approval; never directly invokes a paid provider.",VisualInput),
    "studio_get_provider_job":("Read provider job state; no estimated percentage is invented.",JobInput),
    "studio_get_creative_job":("Read B2 creative job state, session and result.",JobInput),
    "studio_get_provider_usage":("Read recorded usage and cache hits, with uncertain cost distinguished.",BrandInput),
    "studio_attach_generated_asset":("Copy an existing generated asset into the bound active creative job folder. No arbitrary destination and no AI call.",AssetAttachInput),
}

class StudioMCP:
    def __init__(self,store:Store,brand:str,providers:ProviderService|None=None,gateway:Gateway|None=None,job_id:str|None=None,allow_requests=False):
        if brand not in BRANDS or brand not in store.settings.brands:raise ValueError("MCP requires an authorized explicit brand scope.")
        if job_id and not re.fullmatch(IDENT,job_id):raise ValueError("Invalid scoped job ID.")
        self.store=store;self.brand=brand;self.providers=providers or ProviderService(store);self.gateway=gateway or Gateway(store,RunnerConfig.from_env());self.job_id=job_id;self.allow_requests=allow_requests
        self.server=Server("spasta-studio",version="0.3.0")
        @self.server.list_tools()
        async def list_tools():
            return self.tools()
        @self.server.call_tool()
        async def call_tool(name,arguments):
            try:
                return await anyio.to_thread.run_sync(self.call,name,arguments)
            except HTTPException as e:
                code=e.detail.get("code","request_failed") if isinstance(e.detail,dict) else "request_failed"
                msg=e.detail.get("message","Request failed.") if isinstance(e.detail,dict) else "Request failed."
                return types.CallToolResult(isError=True,content=[types.TextContent(type="text",text=code+": "+msg)])
            except (TypeError,ValueError,ValidationError):
                return types.CallToolResult(isError=True,content=[types.TextContent(type="text",text="invalid_input: Invalid request.")])
            except Exception:
                return types.CallToolResult(isError=True,content=[types.TextContent(type="text",text="internal_error: Studio operation failed.")])

    def names(self):
        n=LEGACY_ACTIVE|set(NEW)
        if not self.allow_requests:n-={"studio_request_voice_asset","studio_request_image_asset"}
        if not self.job_id:n-={"studio_attach_generated_asset"}
        return n

    def tools(self):
        out=[]
        for name in sorted(self.names()):
            if name in LEGACY_ACTIVE:
                x=ARCHIVED[name]
                out.append(types.Tool(name=name,description=x["summary"],inputSchema=x["input"],outputSchema=x["output"]))
            else:
                description,model=NEW[name]
                out.append(types.Tool(name=name,description=description,inputSchema=model.model_json_schema()))
        return out

    def call(self,name,args):
        # SDK validates the advertised JSON Schema before dispatch. Validate new typed operations here too.
        if not isinstance(args,dict) or args.get("brandId")!=self.brand:
            fail(403,"forbidden_brand","MCP tool is limited to its configured brand.")
        brand=self.brand
        if name not in self.names():fail(503,"capability_unavailable","Tool is not implemented or not permitted for this session.")
        if name=="studio_list_brands":return {"brands":[{"id":brand,"name":BRANDS[brand]}]}
        if name=="studio_list_projects":
            with self.store.tx() as db:
                records=[]
                for r in db.execute("SELECT * FROM projects WHERE brand=? ORDER BY created_at DESC",(brand,)):
                    p=self.store.public_project(db,r)
                    kind=(p["timeline"] or {}).get("kind","video")
                    if not args.get("kind") or args["kind"]==kind:records.append({"id":r["id"],"name":r["title"],"revision":r["current_revision"]})
                return {"projects":records}
        if name=="studio_get_project":
            with self.store.tx() as db:
                p=self.store.public_project(db,self.store.project(db,brand,args["projectId"]))
                return {"revision":p["revision"],"project":p}
        desc,model=NEW[name];inp=model.model_validate(args)
        if name=="studio_get_capabilities":
            return {"brandId":brand,"availableTools":sorted(self.names()),"archivedUnavailable":sorted(set(ARCHIVED)-LEGACY_ACTIVE),"providerApprovalRequired":True,
                    "humanApprovalToolAvailable":False,"nativeV4FullValidation":False,"publishingAvailable":False}
        if name=="studio_list_generated_assets":
            result=self.providers.assets(brand)
            if inp.query:
                q=inp.query.lower();result["assets"]=[a for a in result["assets"] if q in a["kind"].lower() or q in a["assetId"].lower()]
            return result
        if name=="studio_request_voice_asset":
            return self.providers.request(brand,"voice",VoiceRequest.model_validate(inp.model_dump(exclude={"brandId"})))
        if name=="studio_request_image_asset":
            return self.providers.request(brand,"image",VisualRequest.model_validate(inp.model_dump(exclude={"brandId"})))
        if name=="studio_get_provider_job":return self.providers.get(brand,inp.jobId)
        if name=="studio_get_creative_job":return self.gateway.get(brand,inp.jobId)
        if name=="studio_get_provider_usage":return self.providers.usage(brand)
        if name=="studio_attach_generated_asset":return self.providers.stage_asset(brand,self.job_id,inp.assetId)
        fail(503,"capability_unavailable","Unsupported tool.")

async def run():
    settings=Settings.from_env()
    brand=os.getenv("STUDIO_MCP_BRAND","")
    server=StudioMCP(Store(settings),brand,job_id=os.getenv("STUDIO_MCP_JOB_ID") or None,allow_requests=os.getenv("STUDIO_MCP_ALLOW_PROVIDER_REQUESTS")=="1")
    async with stdio_server() as (read,write):
        await server.server.run(read,write,server.server.create_initialization_options())

if __name__=="__main__":asyncio.run(run())
