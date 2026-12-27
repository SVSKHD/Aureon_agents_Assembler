"""Shared read-only folder validation and transactional registration, used by HTTP import and B2 runner."""
from pydantic import ValidationError
from .core import *

def inspect_folder(root: Path, brand: str, expected_project_id: str | None=None):
    raw=read_json(path_at(root,"manifest.json"))
    try:
        manifest=Manifest.model_validate(raw)
    except ValidationError:
        fail(422,"invalid_manifest","Manifest does not meet the folder manifest v1 contract.")
    if expected_project_id and manifest.project_id != expected_project_id:
        fail(422,"identity_mismatch","Generated project ID does not match reserved job ID.")
    if manifest.brand_id!=brand:
        fail(422,"identity_mismatch","Manifest brand does not match target brand.")
    assets=[]
    roles={}
    seen=set()
    paths=set()
    for a in manifest.assets:
        if a.id in seen or a.path in paths:
            fail(422,"duplicate_asset","Asset IDs and paths must be unique in a manifest.")
        seen.add(a.id); paths.add(a.path)
        p=path_at(root,a.path)
        if a.role=="original_video" and p.suffix.lower() not in (".mp4",".webm",".mov"):
            fail(422,"invalid_media","Original video must be MP4, WebM or MOV.")
        if a.role=="cover" and p.suffix.lower() not in (".jpg",".jpeg",".png",".webp"):
            fail(422,"invalid_media","Cover must be JPG, PNG or WebP.")
        if a.role in ("original_video","cover","caption"):
            if a.role in roles:
                fail(422,"duplicate_asset",f"Only one {a.role} is accepted.")
            roles[a.role]=a.id
        n=p.stat().st_size
        if n==0:
            fail(422,"empty_asset","An asset is empty.")
        sha=file_hash(p)
        if a.sha256 and a.sha256!=sha:
            fail(422,"checksum_mismatch","A manifest checksum does not match the registered file.")
        assets.append({"id":a.id,"path":a.path,"role":a.role,"sha256":sha,"bytes":n,"license":a.license,"attribution":a.attribution})
    if "original_video" not in roles:
        fail(422,"missing_video","Manifest must register its original video.")
    timeline=None
    validation="flattened_only"
    if manifest.native_project:
        timeline=read_json(path_at(root,manifest.native_project))
        try:
            validation=validate_timeline(timeline,brand,manifest.project_id,seen)
        except (TypeError,AttributeError,KeyError,ValueError):
            fail(422,"invalid_timeline","Timeline contains malformed values.")
    # Store source as immutable JSON in revisions. Do not rewrite Claude's files.
    caption=manifest.caption
    if "caption" in roles and not caption:
        a=next(x for x in assets if x["id"]==roles["caption"])
        try:
            path=path_at(root,a["path"])
            if path.stat().st_size>40000: fail(422,"invalid_caption","Caption file exceeds size limit.")
            caption=path.read_text()
            if len(caption)>10000: fail(422,"invalid_caption","Caption exceeds length limit.")
        except UnicodeError:
            fail(422,"invalid_caption","Caption file must be UTF-8.")
    import_hash=hash_obj({"manifest":manifest.model_dump(),"assets":assets,"timeline":timeline,"caption":caption})
    doc={"caption":caption,"timeline":timeline,"timelineValidation":validation,"originalVideoAssetId":roles["original_video"],"coverAssetId":roles.get("cover"),"renderRequired":False,"published":False,"importMode":"native_structure" if timeline else "flattened","originalTimelineHash":hash_obj(timeline)}
    pid=manifest.project_id
    return manifest, assets, doc, import_hash, validation

def import_folder(store: Store,brand: str,folder: str,expected_project_id: str | None=None):
    if brand not in BRANDS or brand not in store.settings.brands:
        fail(404,"brand_not_found","Brand unavailable.")
    if not re.fullmatch(FOLDER,folder):
        fail(422,"invalid_folder","Invalid logical folder identifier.")
    root=path_at(store.settings.media_root,brand+"/"+folder,directory=True)
    manifest, assets, doc, import_hash, validation=inspect_folder(root,brand,expected_project_id)
    pid=manifest.project_id
    with store.tx(write=True) as db:
        existing=db.execute("SELECT * FROM projects WHERE brand=? AND (id=? OR folder=?)",(brand,pid,folder)).fetchall()
        if existing:
            if len(existing)!=1 or existing[0]["id"]!=pid or existing[0]["folder"]!=folder or existing[0]["imported_hash"]!=import_hash:
                fail(409,"import_conflict","This ID or folder is registered with different content; original revisions will not be overwritten.")
            return {"imported":False,"project":store.public_project(db,existing[0]),"warnings":["Already registered; current revision preserved."]}
        db.execute("INSERT INTO projects VALUES(?,?,?,?,?,?,?)",(brand,pid,manifest.title,folder,import_hash,1,now()))
        for a in assets:
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?,?)",(brand,pid,a["id"],a["path"],a["role"],a["sha256"],a["bytes"],a["license"],a["attribution"]))
        db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?)",(brand,pid,1,stable(doc),hash_obj({"doc":doc,"assets":[[a["id"],a["sha256"]] for a in sorted(assets,key=lambda a:a["id"])]}),now()))
        warnings=[] if validation=="legacy_v3_schema" else (["V4 preserved; full native editor validation remains pending. No render support is implied."] if doc["timeline"] else ["Only the original flattened video is editable; original layer structure was not provided."])
        return {"imported":True,"project":store.public_project(db,store.project(db,brand,pid)),"warnings":warnings}
