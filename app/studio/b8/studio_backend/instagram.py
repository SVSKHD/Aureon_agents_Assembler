"""B8 Instagram Login, encrypted credentials and replay-safe Reel publishing.

Private development adapter; use real credentials only after secure Aureon integration.
No credentials leave the backend. All Meta traffic is to fixed official origins.
"""
from __future__ import annotations
from datetime import datetime,timezone
from dataclasses import dataclass
import hashlib,logging,secrets,time,uuid
from urllib.parse import urlencode,urlsplit
import httpx
from cryptography.fernet import Fernet,InvalidToken
from .core import *
from .publishing import Publishing,VerifiedAccount
from .rendering import media_info

REQUIRED=("instagram_business_basic","instagram_business_content_publish")
INSIGHTS="instagram_business_manage_insights"
HANDLE=re.compile(r"^[A-Za-z0-9._]{1,30}$")
DIGITS=re.compile(r"^[0-9]{1,32}$")
CALLBACK="/api/v1/studio/oauth/instagram/callback"
DELIVERY="/api/v1/studio/oauth/instagram/media/"
DDL="""
CREATE TABLE IF NOT EXISTS instagram_oauth(
 state_hash TEXT PRIMARY KEY,brand TEXT NOT NULL,reconnect_id TEXT,
 expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS instagram_candidates(
 id TEXT PRIMARY KEY,brand TEXT NOT NULL,reconnect_id TEXT,account_ref TEXT NOT NULL,username TEXT NOT NULL,
 token BLOB NOT NULL,scopes TEXT NOT NULL,expires REAL NOT NULL,confirm_until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS instagram_credentials(
 brand TEXT NOT NULL,account_id TEXT NOT NULL,account_ref TEXT NOT NULL,username TEXT NOT NULL,
 token BLOB NOT NULL,scopes TEXT NOT NULL,expires REAL NOT NULL,issued REAL NOT NULL,
 PRIMARY KEY(brand,account_id),UNIQUE(account_ref));
CREATE TABLE IF NOT EXISTS instagram_operations(
 target_id TEXT PRIMARY KEY,brand TEXT NOT NULL,account_ref TEXT NOT NULL,
 stage TEXT NOT NULL,container_id TEXT,post_id TEXT,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS instagram_delivery(
 secret_hash TEXT PRIMARY KEY,target_id TEXT NOT NULL,brand TEXT NOT NULL,project_id TEXT NOT NULL,
 asset TEXT NOT NULL,expires REAL NOT NULL);
"""
@dataclass(frozen=True)
class InstagramConfig:
    enabled:bool=False
    app_id:str=""
    app_secret:str=""
    key:str=""
    public_origin:str=""
    graph_version:str=""
    publishing_enabled:bool=False
    include_insights:bool=False
    @classmethod
    def from_env(cls):
        return cls(os.getenv("STUDIO_IG_OAUTH_ENABLED")=="1",os.getenv("STUDIO_IG_APP_ID",""),
          os.getenv("STUDIO_IG_APP_SECRET",""),os.getenv("STUDIO_IG_TOKEN_KEY",""),os.getenv("STUDIO_IG_PUBLIC_ORIGIN",""),
          os.getenv("STUDIO_IG_GRAPH_VERSION",""),os.getenv("STUDIO_IG_PUBLISH_ENABLED")=="1",os.getenv("STUDIO_IG_REQUEST_INSIGHTS")=="1")
    @property
    def available(self):
        try:
            u=urlsplit(self.public_origin); Fernet(self.key.encode())
            return bool(self.enabled and DIGITS.fullmatch(self.app_id) and len(self.app_secret)>=16 and
              u.scheme=="https" and u.hostname and not u.username and not u.password and not u.path and not u.query and not u.fragment and
              re.fullmatch(r"v[0-9]+\.[0-9]+",self.graph_version))
        except (ValueError,TypeError):return False
    @property
    def can_publish(self):return self.available and self.publishing_enabled
    @property
    def callback(self):return self.public_origin+CALLBACK

def digest(s):return hashlib.sha256(s.encode()).hexdigest()
class MetaError(Exception):
    def __init__(self,status=0,code=None):self.status=status;self.code=code;super().__init__("Instagram request failed.")
class Meta:
    def __init__(self,cfg,transport=None):
        self.cfg=cfg;self.transport=transport
    def request(self,method,url,*,token=None,data=None,params=None):
        # Prevent credential-bearing query strings from entering routine HTTP logs.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        try:
            with httpx.Client(timeout=30,follow_redirects=False,trust_env=False,transport=self.transport) as c:
                with c.stream(method,url,headers={"Authorization":"Bearer "+token} if token else {},data=data,params=params) as r:
                    raw=b""
                    for chunk in r.iter_bytes():
                        raw+=chunk
                        if len(raw)>512*1024:raise MetaError()
                    result=json.loads(raw)
                    if not isinstance(result,dict):raise MetaError()
                    if not r.is_success or "error" in result:
                        err=result.get("error",{})
                        raise MetaError(r.status_code,err.get("code") if isinstance(err,dict) else None)
                    return result
        except MetaError:raise
        except Exception:raise MetaError() from None
    def graph(self,method,path,token,**kw):
        return self.request(method,"https://graph.instagram.com/"+self.cfg.graph_version+"/"+path,token=token,**kw)
    def exchange(self,code):
        r=self.request("POST","https://api.instagram.com/oauth/access_token",data={"client_id":self.cfg.app_id,"client_secret":self.cfg.app_secret,
           "grant_type":"authorization_code","redirect_uri":self.cfg.callback,"code":code})
        if isinstance(r.get("data"),list) and len(r["data"])==1:r=r["data"][0]
        short=r.get("access_token");account=str(r.get("user_id",""));perms=r.get("permissions")
        if isinstance(perms,str):perms=[x.strip() for x in perms.split(",")]
        if not isinstance(short,str) or not short or not DIGITS.fullmatch(account) or not isinstance(perms,list) or not set(REQUIRED)<=set(perms):
            raise MetaError()
        long=self.request("GET","https://graph.instagram.com/access_token",params={"grant_type":"ig_exchange_token","client_secret":self.cfg.app_secret,"access_token":short})
        token=long.get("access_token");seconds=long.get("expires_in")
        if not isinstance(token,str) or not token or not isinstance(seconds,int) or seconds<=0:raise MetaError()
        me=self.graph("GET","me",token,params={"fields":"user_id,username"})
        ref=str(me.get("user_id",""));username=me.get("username","")
        if ref!=account or not isinstance(username,str) or not HANDLE.fullmatch(username):raise MetaError()
        return ref,username,token,sorted(set(perms)&set((*REQUIRED,INSIGHTS))),time.time()+seconds
    def refresh(self,token):
        r=self.request("GET","https://graph.instagram.com/refresh_access_token",params={"grant_type":"ig_refresh_token","access_token":token})
        if not isinstance(r.get("access_token"),str) or not isinstance(r.get("expires_in"),int) or r["expires_in"]<=0:raise MetaError()
        return r["access_token"],time.time()+r["expires_in"]

class Start(Strict):
    reconnect_account_id:str|None=Field(default=None,pattern=IDENT)
class Confirm(Strict):
    candidate_id:str=Field(pattern=IDENT)
    confirm_account:Literal[True]

class Instagram:
    def __init__(self,store,publishing,cfg=None,meta=None):
        self.store=store;self.p=publishing;self.cfg=cfg or InstagramConfig.from_env();self.meta=meta or Meta(self.cfg)
        with store.tx(write=True) as db:db.executescript(DDL)
        publishing.instagram=self
    def require(self):
        if not self.cfg.available:fail(503,"instagram_unconfigured","Instagram authorization is not configured.")
    def crypt(self):return Fernet(self.cfg.key.encode())
    def prune(self,db):
        clock=time.time()
        db.execute("DELETE FROM instagram_oauth WHERE expires<?",(clock,))
        db.execute("DELETE FROM instagram_candidates WHERE confirm_until<?",(clock,))
        db.execute("DELETE FROM instagram_delivery WHERE expires<?",(clock,))
    def start(self,brand,req):
        self.p.brand(brand);self.require()
        state=secrets.token_urlsafe(32)
        with self.store.tx(write=True) as db:
            self.prune(db)
            if req.reconnect_account_id and not db.execute("SELECT 1 FROM social_accounts WHERE brand=? AND id=? AND platform='instagram'",(brand,req.reconnect_account_id)).fetchone():fail(404,"account_not_found","Account unavailable.")
            # At most six unused states per workspace; avoid unbounded OAuth initiations.
            if db.execute("SELECT COUNT(*) FROM instagram_oauth WHERE brand=? AND used=0",(brand,)).fetchone()[0]>=6:fail(429,"oauth_busy","Finish or wait for existing connection attempts.")
            db.execute("INSERT INTO instagram_oauth VALUES(?,?,?,?,0)",(digest(state),brand,req.reconnect_account_id,time.time()+600))
        scopes=list(REQUIRED)+( [INSIGHTS] if self.cfg.include_insights else [])
        return {"authorizationUrl":"https://www.instagram.com/oauth/authorize?"+urlencode({"client_id":self.cfg.app_id,"redirect_uri":self.cfg.callback,
            "response_type":"code","scope":",".join(scopes),"state":state,"enable_fb_login":"0","force_authentication":"1"}),"expiresIn":600}
    def callback(self,state,code,error):
        self.require()
        if not isinstance(state,str) or len(state)>128:fail(400,"invalid_oauth_state","Connection expired or invalid.")
        with self.store.tx(write=True) as db:
            r=db.execute("SELECT * FROM instagram_oauth WHERE state_hash=? AND used=0 AND expires>?",(digest(state),time.time())).fetchone()
            if not r or r["brand"] not in self.store.settings.brands or r["brand"] not in BRANDS:fail(400,"invalid_oauth_state","Connection expired or invalid.")
            db.execute("UPDATE instagram_oauth SET used=1 WHERE state_hash=?",(digest(state),))
        # State is consumed before exchange. Error responses never carry raw code or provider error details.
        brand=r["brand"];path=self.cfg.public_origin+"/connections?"+urlencode({"brand":brand})
        if error or not code or len(code)>4096:return path+"&oauth=cancelled"
        try:
            ref,name,token,scopes,expires=self.meta.exchange(code)
            cand=str(uuid.uuid4())
            with self.store.tx(write=True) as db:
                self.prune(db)
                if r["reconnect_id"]:
                    a=db.execute("SELECT account_ref FROM social_accounts WHERE brand=? AND id=?",(brand,r["reconnect_id"])).fetchone()
                    if not a or a["account_ref"]!=ref:return path+"&oauth=wrong_account"
                if db.execute("SELECT 1 FROM social_accounts WHERE platform='instagram' AND account_ref=? AND brand!=?",(ref,brand)).fetchone():return path+"&oauth=account_in_use"
                db.execute("INSERT INTO instagram_candidates VALUES(?,?,?,?,?,?,?,?,?)",(cand,brand,r["reconnect_id"],ref,name,self.crypt().encrypt(token.encode()),stable(scopes),expires,time.time()+900))
            return path+"&oauth=review&candidate="+cand
        except Exception:return path+"&oauth=failed"
    def candidates(self,brand):
        self.p.brand(brand)
        with self.store.tx() as db:
            return {"candidates":[{"id":r["id"],"username":r["username"],"permissions":json.loads(r["scopes"]),"expiresAt":datetime.fromtimestamp(r["confirm_until"],timezone.utc).isoformat()} for r in db.execute("SELECT * FROM instagram_candidates WHERE brand=? AND confirm_until>? ORDER BY confirm_until",(brand,time.time()))]}
    def confirm(self,brand,req):
        self.require();self.p.brand(brand)
        with self.store.tx(write=True) as db:
            r=db.execute("SELECT * FROM instagram_candidates WHERE id=? AND brand=? AND confirm_until>? AND expires>?",(req.candidate_id,brand,time.time(),time.time())).fetchone()
            if not r:fail(404,"candidate_not_found","Authorization expired. Start again.")
            a=db.execute("SELECT * FROM social_accounts WHERE platform='instagram' AND account_ref=?",(r["account_ref"],)).fetchone()
            if a and a["brand"]!=brand:fail(409,"account_in_use","This Instagram account belongs to another workspace.")
            if r["reconnect_id"] and (not a or r["reconnect_id"]!=a["id"]):fail(409,"wrong_account","Reconnect the original account.")
            aid=a["id"] if a else str(uuid.uuid4())
            # A single Instagram identity per brand is intentional in this first implementation.
            if db.execute("SELECT 1 FROM social_accounts WHERE brand=? AND platform='instagram' AND id!=? AND connected=1",(brand,aid)).fetchone():fail(409,"disconnect_first","Disconnect the existing Instagram account first.")
            db.execute("""INSERT INTO social_accounts VALUES(?,?,?,?,?,?,?) ON CONFLICT(brand,id)
              DO UPDATE SET display_name=excluded.display_name,connected=1,updated_at=excluded.updated_at""",(brand,aid,"instagram",r["account_ref"],"@"+r["username"],1,now()))
            db.execute("""INSERT INTO instagram_credentials VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(brand,account_id)
              DO UPDATE SET username=excluded.username,token=excluded.token,scopes=excluded.scopes,expires=excluded.expires,issued=excluded.issued""",
                (brand,aid,r["account_ref"],r["username"],r["token"],r["scopes"],r["expires"],time.time()))
            db.execute("DELETE FROM instagram_candidates WHERE id=?",(req.candidate_id,))
        return {"accountId":aid,"username":r["username"],"connected":True}
    def discard(self,brand,cid):
        self.p.brand(brand)
        with self.store.tx(write=True) as db:
            db.execute("DELETE FROM instagram_candidates WHERE id=? AND brand=?",(cid,brand))
        return {"discarded":True}
    def disconnect(self,brand,aid):
        self.p.brand(brand)
        with self.store.tx(write=True) as db:
            a=db.execute("SELECT * FROM social_accounts WHERE brand=? AND id=? AND platform='instagram'",(brand,aid)).fetchone()
            if not a:fail(404,"account_not_found","Account unavailable.")
            if db.execute("SELECT 1 FROM publication_targets WHERE brand=? AND account_id=? AND status IN ('sending','pending_verification','needs_review')",(brand,aid)).fetchone():fail(409,"publication_in_progress","Resolve in-progress or uncertain publication before disconnecting.")
            db.execute("DELETE FROM instagram_credentials WHERE brand=? AND account_id=?",(brand,aid))
            db.execute("UPDATE social_accounts SET connected=0,updated_at=? WHERE brand=? AND id=?",(now(),brand,aid))
            ids=[x["id"] for x in db.execute("SELECT id FROM publication_targets WHERE brand=? AND account_id=? AND status='scheduled'",(brand,aid))]
            for tid in ids:
                db.execute("UPDATE publication_targets SET status='failed',reason='account_disconnected',updated_at=? WHERE id=?",(now(),tid));self.p._event(db,tid,"account_disconnected")
        # Local credential removal; remote consent can also be revoked in Instagram settings.
        return {"connected":False}
    def metadata(self,db,brand,aid):
        r=db.execute("SELECT username,scopes,expires FROM instagram_credentials WHERE brand=? AND account_id=?",(brand,aid)).fetchone()
        if not r:return None
        return {"username":r["username"],"permissions":json.loads(r["scopes"]),"expiresAt":datetime.fromtimestamp(r["expires"],timezone.utc).isoformat(),
                "connectionStatus":"connected" if self.cfg.available and r["expires"]>time.time() else "reconnect_required","method":"instagram_oauth"}
    def token(self,brand,aid,ref):
        self.require()
        with self.store.tx() as db:
            r=db.execute("""SELECT c.* FROM instagram_credentials c JOIN social_accounts a ON a.brand=c.brand AND a.id=c.account_id
                WHERE c.brand=? AND c.account_id=? AND c.account_ref=? AND a.connected=1 AND c.expires>?""",(brand,aid,ref,time.time())).fetchone()
            if not r:fail(409,"reconnect_required","Instagram connection expired or disconnected.")
            try:return self.crypt().decrypt(r["token"]).decode()
            except InvalidToken:fail(409,"reconnect_required","Credential key unavailable. Reconnect Instagram.")
    def refresh_due(self):
        if not self.cfg.available:return {"refreshed":0,"failed":0}
        clock=time.time();done=failed=0
        with self.store.tx(write=True) as db:
            self.prune(db)
            rows=[dict(r) for r in db.execute("SELECT * FROM instagram_credentials WHERE expires>? AND expires<? AND issued<?",(clock,clock+14*86400,clock-86400)) if r["brand"] in self.store.settings.brands and r["brand"] in BRANDS]
        for r in rows:
            try:
                token=self.crypt().decrypt(r["token"]).decode();t,expires=self.meta.refresh(token)
                with self.store.tx(write=True) as db:
                    # CAS avoids reviving a disconnected or independently reauthorized account.
                    done+=db.execute("UPDATE instagram_credentials SET token=?,expires=?,issued=? WHERE brand=? AND account_id=? AND token=?",(self.crypt().encrypt(t.encode()),expires,time.time(),r["brand"],r["account_id"],r["token"])).rowcount
            except Exception:failed+=1
        return {"refreshed":done,"failed":failed}
    def issue(self,db,r,snap,asset):
        secret=secrets.token_urlsafe(32)
        db.execute("INSERT INTO instagram_delivery VALUES(?,?,?,?,?,?)",(digest(secret),r["id"],r["brand"],snap["projectId"],stable(asset),time.time()+3600))
        return self.cfg.public_origin+DELIVERY+secret
    def media(self,secret):
        if not self.cfg.can_publish or not re.fullmatch(r"[A-Za-z0-9_-]{43}",secret):fail(404,"media_unavailable","Media unavailable.")
        with self.store.tx() as db:
            r=db.execute("""SELECT d.* FROM instagram_delivery d JOIN publication_targets t ON t.id=d.target_id
              WHERE d.secret_hash=? AND d.expires>? AND t.status IN ('sending','pending_verification')""",(digest(secret),time.time())).fetchone()
            if not r or r["brand"] not in self.store.settings.brands or r["brand"] not in BRANDS:fail(404,"media_unavailable","Media unavailable.")
            return self.p._path(db,r["brand"],r["project_id"],json.loads(r["asset"]))

class InstagramPublisher:
    """Direct Meta publishing; persisted container + publish-intent prevent re-upload/repost."""
    def __init__(self,s):self.s=s
    def invoke(self,r,snap,video=None,cover=None):
        s=self.s;meta=s.meta;ref=r["account_ref"];tid=r["id"]
        ident={"platform":"instagram","accountRef":ref}
        def reject():return {**ident,"status":"rejected_before_upload","uploadStarted":False}
        if not s.cfg.can_publish or not DIGITS.fullmatch(ref):return reject()
        try:token=s.token(r["brand"],r["account_id"],ref)
        except HTTPException:
            if r["mode"]=="upload":return reject()
            raise
        if r["mode"]=="upload":
            # Only MP4/MOV Reel uploads in this direct adapter; format failures are local.
            if not video or video.suffix.lower() not in (".mp4",".mov") or video.stat().st_size>1_000_000_000 or len(snap["caption"])>2200:return reject()
            try:
                m=media_info(video)
                if m["codec"] not in ("h264","hevc") or m["audioCodec"] not in (None,"aac") or not 3<=m["duration"]<=900 or not 23<=float(__import__("fractions").Fraction(m["fps"]))<=60 or m["width"]>1920:return reject()
            except Exception:return reject()
            if cover and cover.suffix.lower() not in (".jpg",".jpeg"):return reject()
            with s.store.tx(write=True) as db:
                existing=db.execute("SELECT 1 FROM instagram_operations WHERE target_id=?",(tid,)).fetchone()
                if existing:raise ValueError("existing Instagram operation")
                db.execute("INSERT INTO instagram_operations VALUES(?,?,?,?,?,?,?)",(tid,r["brand"],ref,"creating",None,None,time.time()))
                url=s.issue(db,r,snap,snap["video"]);cover_url=s.issue(db,r,snap,snap["cover"]) if cover else None
            body={"media_type":"REELS","video_url":url,"caption":snap["caption"],"share_to_feed":"true"}
            if cover_url:body["cover_url"]=cover_url
            result=meta.graph("POST",ref+"/media",token,data=body)
            cid=str(result.get("id",""))
            if not DIGITS.fullmatch(cid):raise ValueError("invalid container")
            with s.store.tx(write=True) as db:db.execute("UPDATE instagram_operations SET stage='processing',container_id=? WHERE target_id=?",(cid,tid))
            return {**ident,"status":"pending_verification","providerRef":cid}
        with s.store.tx() as db:
            op=db.execute("SELECT * FROM instagram_operations WHERE target_id=? AND brand=? AND account_ref=?",(tid,r["brand"],ref)).fetchone()
        if not op or op["container_id"]!=r["provider_ref"]:raise ValueError("container mismatch")
        cid=op["container_id"];pending={**ident,"status":"pending_verification","providerRef":cid}
        if op["stage"]=="processing":
            if time.time()-op["created"]>3500:raise ValueError("container processing timed out")
            status=meta.graph("GET",cid,token,params={"fields":"status_code"}).get("status_code")
            if status=="IN_PROGRESS":return pending
            if status!="FINISHED":raise ValueError("container not publishable")
            # Record intent before the non-idempotent POST. Never retry an uncertain publish.
            with s.store.tx(write=True) as db:db.execute("UPDATE instagram_operations SET stage='publishing' WHERE target_id=? AND stage='processing'",(tid,))
            post=str(meta.graph("POST",ref+"/media_publish",token,data={"creation_id":cid}).get("id",""))
            if not DIGITS.fullmatch(post):raise ValueError("invalid post ID")
            with s.store.tx(write=True) as db:db.execute("UPDATE instagram_operations SET stage='verifying',post_id=? WHERE target_id=?",(post,tid))
        elif op["stage"]=="verifying":post=op["post_id"]
        else:raise ValueError("publish outcome uncertain")
        # Once post ID exists only read verification, never publish again.
        try:details=meta.graph("GET",post,token,params={"fields":"id,permalink,timestamp,media_type"})
        except MetaError:
            if time.time()-op["created"]>86400:raise
            return pending
        if str(details.get("id",""))!=post or not details.get("permalink") or not details.get("timestamp"):raise ValueError("post not verified")
        return {**ident,"status":"published","verified":True,"providerRef":cid,"postId":post,"postUrl":details["permalink"],"publishedAt":details["timestamp"]}

class RoutedBridge:
    def __init__(self,instagram,external):self.ig=instagram;self.external=external
    def invoke(self,r,snap,video=None,cover=None):
        if r["platform"]=="instagram" and self.ig.cfg.can_publish:
            with self.ig.store.tx() as db:direct=self.ig.metadata(db,r["brand"],r["account_id"])
            if direct:return InstagramPublisher(self.ig).invoke(r,snap,video,cover)
        return self.external.invoke(r,snap,video,cover)
