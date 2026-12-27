"""The editor's own MCP tool names (Phase 2, docs/studio-phase2-mcp-tools.json) on the Studio API.

`studio_mcp.py serve --editor` offers them beside Studio's tools. Every tool here is a few calls of
the same API with the same session and limits; the inputs are the editor's contract, unchanged.
A name that Studio cannot serve as the contract says is in NOT_OFFERED with the reason and what to
use instead: nothing pretends (docs/58-studio-phase2.md).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

CONTRACT = Path(__file__).resolve().parents[1] / "docs" / "studio-phase2-mcp-tools.json"
Args = dict[str, Any]
Call = Callable[..., Awaitable[Any]]  # call(method, path, query=, body=) -> the answer
WAIT_S = 100.0
SECONDS_PER_FRAME = 0.65  # measured at 1080 x 1920 on two cores; an estimate, not a promise

NOT_OFFERED = {
    "studio_export_project": "Studio has no package download. Read the timeline with "
    "studio_get_project; files are served one by one.",
    "studio_import_project": "Studio fetches nothing from a web address. Put the folder on the "
    "server and use studio_import_claude_project.",
    "studio_upload_asset": "A file belongs to a project, and the bytes cannot pass through MCP. "
    "Upload it in Studio, or put a folder on the server and import it.",
    "studio_generate_voiceover": "It costs money and the contract has no limit for it. Use "
    "start_creative_job with kind narration, which names the most it may cost.",
    "studio_render_scene": "An export makes only the changed scenes anyway: studio_render_project.",
    "studio_submit_approval": "Approving is a person's decision, made in Studio.",
    "studio_schedule_publish": "The contract does not name the project of the approval. Use "
    "schedule_approved_post.",
    "studio_get_usage": "Render time is not kept per brand. Use get_creative_budget and "
    "list_creative_runs for tokens and money.",
    "studio_propose_correction": "Proposals are not kept. Use studio_preview_patch and show the "
    "person the result.",
    "studio_report_progress": "Studio reads the progress of its own jobs; nobody reports it.",
}


class Refused(Exception):
    """Said to the model as the tool's error."""


P = "/brands/{brandId}/projects/{projectId}"


def _scenes(parts: list[str]) -> list[str]:
    return [p.removeprefix("scene:") for p in parts if p.startswith("scene:")]


async def _patch(call: Call, a: Args, *patches: Args, scope: Args | None = None) -> Args:
    out = await call(
        "post", P + "/patches", a,
        body={"base_revision": a["baseRevision"], "patches": list(patches), "scope": scope or {}},
    )  # fmt: skip
    return _changed(out)


def _changed(out: Args) -> Args:
    return {
        "revision": out["revision"]["number"],
        "invalidatedSceneIds": _scenes(out["changed_parts"]),
        "_new": out,
    }


async def _now(call: Call, a: Args) -> int:
    return int((await call("get", P, a))["current_revision"])


async def _timeline(call: Call, a: Args, number: int) -> Args:
    out = await call("get", f"{P}/revisions/{number}", a)
    if out["timeline"] is None:
        raise Refused("This is a finished video without layers; use cut_video.")
    timeline: Args = out["timeline"]
    return timeline


async def _clip(call: Call, a: Args) -> Args:
    clips = (await _timeline(call, a, a["baseRevision"]))["clips"]
    found = next((c for c in clips if c["id"] == a["clipId"]), None)
    if found is None:
        raise Refused(f"There is no clip {a['clipId']}.")
    return dict(found)


async def _import(call: Call, a: Args, ref: str) -> Args:
    m = re.fullmatch(
        r"spasta://projects/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)(?:/(?:claude-project\.json)?)?", ref
    )
    if m is None or m[1] != a["brandId"]:
        raise Refused(
            "Only a folder of this brand on the server: spasta://projects/<brand>/<folder>."
        )
    key = a["idempotencyKey"]
    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,120}", key):
        key = "mcp-" + hashlib.sha256(key.encode()).hexdigest()
    job = await call("post", "/brands/{brandId}/imports", a,
                     body={"folder": m[2], "idempotency_key": key})  # fmt: skip
    for _ in range(round(WAIT_S)):
        if job["status"] not in ("queued", "running"):
            break
        await asyncio.sleep(1)
        job = await call("get", f"/brands/{{brandId}}/jobs/{job['id']}", a)
    if job["status"] != "succeeded":
        what = job.get("error") or job["status"]
        raise Refused(f"Import job {job['id']}: {what}. Look again with studio_get_job_status.")
    pid = job["result"]["project_id"]
    rev = await call("get", P + "/revisions/1", {**a, "projectId": pid})
    warnings = ((rev["timeline"] or {}).get("origin") or {}).get("warnings") or []
    return {"projectId": pid, "revision": 1, "warnings": warnings}


# --- reading -----------------------------------------------------------------------------------


async def list_brands(call: Call, a: Args) -> Args:
    return {"brands": [{"id": b["id"], "name": b["name"]} for b in await call("get", "/brands", a)]}


async def list_projects(call: Call, a: Args) -> Args:
    rows: list[Args] = []
    query: Args = {"limit": 100}
    while a.get("kind", "video") == "video":  # Studio has no other kind
        page = await call("get", "/brands/{brandId}/projects", a, query=query)
        rows += [
            {"id": p["id"], "name": p["title"], "revision": p["current_revision"]}
            for p in page["items"]
        ]
        if page["next_cursor"] is None:
            break
        query["cursor"] = page["next_cursor"]
    return {"projects": rows}


async def get_project(call: Call, a: Args) -> Args:
    number = await _now(call, a)
    return {"revision": number, "project": await _timeline(call, a, number)}


async def list_assets(call: Call, a: Args) -> Args:
    query: Args = {"limit": 200} | ({"q": a["query"]} if a.get("query") else {})
    page = await call("get", "/brands/{brandId}/library", a, query=query)
    if page["total"] > len(page["items"]):
        raise Refused(f"The library has {page['total']} matches; give a narrower query.")
    return {
        "assets": [
            {"id": str(i["id"]), "name": i["name"], "kind": i["kind"]} for i in page["items"]
        ]
    }


async def _plan(call: Call, a: Args) -> Args:
    plan: Args = await call("get", f"{P}/revisions/{await _now(call, a)}/render-plan", a)
    return plan


async def render_impact(call: Call, a: Args) -> Args:
    plan = await _plan(call, a)
    if plan["mode"] == "original" or plan["export"]:
        rows, todo = plan["parts"], []
    else:
        rows, todo = plan["parts"], [p for p in plan["parts"] if not p["ready"]]
    frames = sum(p["frames"] for p in todo if p["kind"] == "picture")
    return {
        "changedSceneIds": _scenes([p["id"] for p in todo]),
        "cachedSceneIds": _scenes([p["id"] for p in rows if p not in todo]),
        "audioRemix": any(p["kind"] == "sound" for p in todo),
        "estimatedSeconds": round(frames * SECONDS_PER_FRAME),
    }


async def render_plan(call: Call, a: Args) -> Args:
    plan = await _plan(call, a)
    todo = [] if plan["mode"] == "original" else [p for p in plan["parts"] if not p["ready"]]
    kind = "original" if plan["mode"] == "original" else "exported" if plan["export"] else "render"
    return {
        "kind": kind,
        "changedSceneIds": _scenes([p["id"] for p in todo]) if kind == "render" else [],
        # A scene made again only for the scene before it is among the changed ones.
        "dependencySceneIds": [],
        "audioChanged": kind == "render" and any(p["kind"] == "sound" for p in todo),
        "contentKey": plan["visual_hash"],
    }


async def scene_context(call: Call, a: Args) -> Args:
    number = await _now(call, a)
    t = await _timeline(call, a, number)
    scene = next((s for s in t["scenes"] if s["id"] == a["sceneId"]), None)
    if scene is None:
        raise Refused(f"There is no scene {a['sceneId']}.")
    clips = [c for c in t["clips"] if c.get("sceneId") == scene["id"]]
    meta = scene.get("meta") or {}
    return {
        "revision": number, "script": meta.get("script", ""), "clips": clips,
        "assetIds": sorted({c["assetId"] for c in clips if c.get("assetId")}),
        "locked": bool(meta.get("locked")),
    }  # fmt: skip


async def job_status(call: Call, a: Args) -> Args:
    job = await call("get", "/brands/{brandId}/jobs/{jobId}", a)
    status = {"succeeded": "done", "needs_review": "failed"}.get(job["status"], job["status"])
    out = {"status": status, "progress": 1 if status == "done" else job["progress"] / 100}
    if status == "failed":
        out["error"] = job.get("error") or job.get("error_code") or job["status"]
    return out


async def preview_patch(call: Call, a: Args) -> Args:
    out = await call(
        "post", P + "/patches/preview", a,
        body={"base_revision": await _now(call, a), "patches": a["patches"]},
    )  # fmt: skip
    return {
        "invalidatedSceneIds": _scenes(out["changed_parts"]),
        "audioRemix": "sound" in out["changed_parts"],
        "problems": [] if out["ok"] else [out["problem"]],
    }


# --- changing ----------------------------------------------------------------------------------


async def create_project(call: Call, a: Args) -> Args:
    if a["fps"] != int(a["fps"]):
        raise Refused("fps must be a whole number.")
    body = {"title": a["name"], "fps": int(a["fps"]), "aspect": a["aspect"], "brief": a["brief"]}
    out = await call("post", "/brands/{brandId}/projects", a, body=body)
    return {"projectId": out["project_id"]}


async def import_claude_project(call: Call, a: Args) -> Args:
    if a["manifestVersion"] != 1:
        raise Refused("Studio reads version 1 of the Claude package.")
    return await _import(call, a, a["manifestRef"])


async def create_scene(call: Call, a: Args) -> Args:
    outline = await call("get", f"{P}/revisions/{a['baseRevision']}/outline", a)
    before = outline["scenes"][: a["index"]]
    at = sum(s["duration"] for s in before)
    spec = {"mode": "scene", "name": a["name"]}
    out = await _patch(
        call, a, {"op": "insertFrames", "at": at, "frames": a["durationFrames"], "spec": spec}
    )
    return {"sceneId": out["_new"]["new_scenes"][0], **out}


async def update_scene(call: Call, a: Args) -> Args:
    return await _patch(
        call, a, {"op": "update", "sceneId": a["sceneId"], "value": a["value"]},
        scope={"sceneId": a["sceneId"]} if "duration" not in a["value"] else None,
    )  # fmt: skip


async def delete_scene(call: Call, a: Args) -> Args:
    outline = await call("get", f"{P}/revisions/{a['baseRevision']}/outline", a)
    s = next((s for s in outline["scenes"] if s["id"] == a["sceneId"]), None)
    if s is None:
        raise Refused(f"There is no scene {a['sceneId']}.")
    end = s["start"] + s["duration"]
    return await _patch(call, a, {"op": "removeRange", "from": s["start"], "to": end})


async def add_clip(call: Call, a: Args) -> Args:
    clip = {**a["clip"], "id": a["clip"].get("id") or f"clip_{uuid.uuid4().hex[:12]}"}
    out = await _patch(call, a, {"op": "insert", "clip": clip})
    return {"clipId": out["_new"]["new_clips"][0], **out}


async def remove_clip(call: Call, a: Args) -> Args:
    return await _patch(call, a, {"op": "delete", "clipId": a["clipId"]})


async def split_clip(call: Call, a: Args) -> Args:
    out = await _patch(call, a, {"op": "split", "clipId": a["clipId"], "frame": a["frame"]})
    return {"newClipId": out["_new"]["new_clips"][0], **out}


async def trim_clip(call: Call, a: Args) -> Args:
    return await _patch(
        call, a,
        {"op": "trim", "clipId": a["clipId"], "edge": a["edge"], "delta": a["deltaFrames"]},
    )  # fmt: skip


async def insert_frames(call: Call, a: Args) -> Args:
    spec = {"mode": a["mode"]} | ({"assetId": a["assetId"]} if a.get("assetId") else {})
    return await _patch(
        call, a, {"op": "insertFrames", "at": a["atFrame"], "frames": a["frames"], "spec": spec}
    )


async def remove_frames(call: Call, a: Args) -> Args:
    return await _patch(call, a, {"op": "removeRange", "from": a["fromFrame"], "to": a["toFrame"]})


async def _set(call: Call, a: Args, **value: Any) -> Args:
    return await _patch(
        call, a, {"op": "update", "clipId": a["clipId"], "value": value},
        scope={"clipId": a["clipId"]},
    )  # fmt: skip


async def apply_effect(call: Call, a: Args) -> Args:
    effects = (await _clip(call, a)).get("effects") or []
    iid = f"fx_{uuid.uuid4().hex[:8]}"
    new = {"iid": iid, "id": a["effectId"], "v": 1, "on": True, "params": a["params"]}
    return {"instanceId": iid, **await _set(call, a, effects=[*effects, new])}


async def update_effect(call: Call, a: Args) -> Args:
    effects = [dict(e) for e in (await _clip(call, a)).get("effects") or []]
    e = next((e for e in effects if e["iid"] == a["instanceId"]), None)
    if e is None:
        raise Refused(f"This clip has no effect {a['instanceId']}.")
    if "on" in a:
        e["on"] = a["on"]
    e["params"] = {**e["params"], **a.get("params", {})}
    return await _set(call, a, effects=effects)


async def add_keyframe(call: Call, a: Args) -> Args:
    keys = [
        k for k in (await _clip(call, a))["keyframes"]
        if (k["prop"], k["frame"]) != (a["property"], a["frame"])
    ]  # fmt: skip
    new = {"frame": a["frame"], "prop": a["property"], "value": a["value"], "easing": a["easing"]}
    rows = sorted([*keys, new], key=lambda k: (k["prop"], k["frame"]))
    return await _set(call, a, keyframes=rows)


async def replace_asset(call: Call, a: Args) -> Args:
    return await _patch(call, a, {"op": "replace", "clipId": a["clipId"], "assetId": a["assetId"]})


async def apply_patch(call: Call, a: Args) -> Args:
    return await _patch(call, a, *a["patches"], scope=a["scope"])


async def render_project(call: Call, a: Args) -> Args:
    plan = await _plan(call, a)
    size = (plan["width"], plan["height"])
    if a["format"] != "mp4-h264" or (all(size) and (a["width"], a["height"]) != size):
        raise Refused(f"Studio exports H.264 MP4 in the project's own size, {size[0]} x {size[1]}.")
    if plan["fps"] is not None and a["fps"] != _rate(plan["fps"]):
        raise Refused(f"Studio exports at the project's own {plan['fps']} frames per second.")
    number = plan["revision"]
    if plan["mode"] == "original" or plan["export"]:
        there = (plan["export"] or {}).get("id", "the imported file")
        raise Refused(f"Nothing to render: revision {number} has its video already ({there}).")
    impact = await render_impact(call, a)
    every = await call(
        "get", "/brands/{brandId}/jobs", a, query={"kind": "render", "open_only": "true"}
    )
    # A repeated call finds the job of the first one.
    job = next((j for j in every if j["project_id"] == a["projectId"]), None)
    if job is None:
        body = {"revision": number, "idempotency_key": f"mcp-{uuid.uuid4().hex}"}
        out = await call("post", P + "/renders", a, body=body)
        job = out["job"]
        if job is None:
            raise Refused(f"Nothing to render: the video exists already ({out['export']['id']}).")
    return {"jobId": job["id"], "estimatedSeconds": impact["estimatedSeconds"]}


def _rate(text: str) -> float:
    top, _, bottom = text.partition("/")
    return float(top) / float(bottom or 1)


TOOLS: dict[str, tuple[str, Callable[[Call, Args], Awaitable[Args]]]] = {
    "studio_list_brands": ("view", list_brands),
    "studio_list_projects": ("view", list_projects),
    "studio_get_project": ("view", get_project),
    "studio_list_assets": ("view", list_assets),
    "studio_get_render_impact": ("view", render_impact),
    "studio_get_render_plan": ("view", render_plan),
    "studio_get_scene_context": ("view", scene_context),
    "studio_get_job_status": ("view", job_status),
    "studio_preview_patch": ("view", preview_patch),
    "studio_create_project": ("edit", create_project),
    "studio_import_claude_project": ("edit", import_claude_project),
    "studio_create_scene": ("edit", create_scene),
    "studio_update_scene": ("edit", update_scene),
    "studio_delete_scene": ("edit", delete_scene),
    "studio_add_clip": ("edit", add_clip),
    "studio_remove_clip": ("edit", remove_clip),
    "studio_split_clip": ("edit", split_clip),
    "studio_trim_clip": ("edit", trim_clip),
    "studio_insert_frames": ("edit", insert_frames),
    "studio_remove_frames": ("edit", remove_frames),
    "studio_apply_effect": ("edit", apply_effect),
    "studio_update_effect": ("edit", update_effect),
    "studio_add_keyframe": ("edit", add_keyframe),
    "studio_replace_asset": ("edit", replace_asset),
    "studio_apply_patch": ("edit", apply_patch),
    "studio_render_project": ("edit", render_project),
}


# Where Studio differs from what the contract's one line lets one expect.
NOTES = {
    "studio_list_assets": "The brand's library. use_library_item makes one a file of a project; "
    "the other tools take that file's id.",
    "studio_import_claude_project": "manifestRef: spasta://projects/<brand>/<folder>.",
    "studio_render_project": "Only H.264 in the project's own size and frame rate.",
    "studio_get_render_impact": "Of the newest revision. The seconds are an estimate.",
}


def contracts() -> dict[str, Args]:
    return {t["name"]: t for t in json.loads(CONTRACT.read_text())}


TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
    "array": (list,), "object": (dict,),
}  # fmt: skip


def problem(schema: Args, value: Any, at: str = "arguments") -> str | None:
    """What is wrong with a value, for the parts of JSON Schema that the contract uses."""
    if "anyOf" in schema:
        found = [problem(s, value, at) for s in schema["anyOf"]]
        return None if None in found else found[0]
    if kind := schema.get("type"):
        if kind == "null":
            return None if value is None else f"{at}: must be null"
        if not isinstance(value, TYPES[kind]) or (kind != "boolean" and isinstance(value, bool)):
            return f"{at}: must be of type {kind}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{at}: one of {', '.join(map(str, schema['enum']))}"
    if "const" in schema and value != schema["const"]:
        return f"{at}: must be {schema['const']}"
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            return f"{at}: wrong length"
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return f"{at}: does not match {schema['pattern']}"
    if isinstance(value, int | float) and not (
        schema.get("minimum", value) <= value <= schema.get("maximum", value)
    ):
        return f"{at}: out of range"
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            return f"{at}: wrong number of entries"
        first = schema.get("prefixItems", [])
        for i, v in enumerate(value):
            one = first[i] if i < len(first) else schema.get("items")
            if isinstance(one, dict) and (bad := problem(one, v, f"{at}[{i}]")):
                return bad
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                return f"{at}: {k} is missing"
        for k, v in value.items():
            if k not in props and schema.get("additionalProperties") is False:
                return f"{at}: {k} is unknown"
            if k in props and (bad := problem(props[k], v, f"{at}.{k}")):
                return bad
    return None


async def run(name: str, call: Call, a: Args) -> str:
    out = await TOOLS[name][1](call, a)
    return json.dumps({k: v for k, v in out.items() if k != "_new"}, ensure_ascii=False)
