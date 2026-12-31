"""Write the OpenAPI document of Spasta Studio only (docs/54-studio.md, docs/55-studio-frontend.md).

    python scripts/export_studio_openapi.py                    # -> docs/openapi-studio.json
    python scripts/export_studio_openapi.py --out -            # stdout

Builds the app with placeholder settings (nothing is connected, no secret is read) and keeps the
/api/v1/studio paths with the schemas they use. It adds what FastAPI cannot describe by itself:
the session cookie, the CSRF header of every change, the error body, and the permission each
route needs (`x-permission`). Generated titles and the control centre's `x-ui` are left out, so
the file changes only when the contract does. tests/test_studio_contract.py compares it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.v1 import (
    studio,
    studio_content,
    studio_context,
    studio_creative,
    studio_editor,
    studio_insights,
    studio_library,
    studio_motion,
    studio_planner,
    studio_publishing,
    studio_qa,
    studio_retention,
    studio_speech,
)
from app.core.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "openapi-studio.json"
MCP_OUT = ROOT / "docs" / "mcp-studio.json"
API = "/api"
PREFIX = "/api/v1/studio"
MODULES = (
    studio,
    studio_context,
    studio_motion,
    studio_speech,
    studio_editor,
    studio_creative,
    studio_publishing,
    studio_qa,
    studio_insights,
    studio_library,
    studio_planner,
    studio_retention,
    studio_content,
)
ERROR = {
    "type": "object",
    "required": ["detail"],
    "properties": {
        "detail": {
            "description": (
                "Studio's own errors are the object. Signing in, CSRF and the administrator role "
                "answer a plain string, and an invalid request (422) FastAPI's list."
            ),
            "anyOf": [
                {
                    "type": "object",
                    "required": ["code", "message"],
                    "properties": {"code": {"type": "string"}, "message": {"type": "string"}},
                },
                {"type": "string"},
                {"type": "array", "items": {"type": "object"}},
            ],
        }
    },
}
CSRF = {
    "name": "X-CSRF-Token",
    "in": "header",
    "required": True,
    "description": "The value of the CSRF cookie.",
    "schema": {"type": "string"},
}


def _names(dependant: Any) -> set[str]:
    out: set[str] = set()
    for sub in dependant.dependencies:
        out |= {getattr(sub.call, "__name__", "")} | _names(sub)
    return out


def permissions() -> dict[tuple[str, str], str]:
    """(method, path) -> view, edit, approve, publish, connect, admin or signed-in."""
    out: dict[tuple[str, str], str] = {}
    for module in MODULES:
        for route in module.router.routes:
            if not isinstance(route, APIRoute):
                continue
            names = _names(route.dependant)
            brand = [
                n.removeprefix("studio_brand_") for n in names if n.startswith("studio_brand_")
            ]
            if "require_admin" in names:
                need = "admin"
            elif brand:
                need = brand[0]
            else:
                need = "signed-in" if "get_current" in names else "public"
            for method in route.methods or ():
                out[method.lower(), API + route.path] = need
    return out


def _strip(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            k: _strip(v)
            for k, v in node.items()
            if k != "x-ui" and not (k == "title" and isinstance(v, str))
        }
    return [_strip(v) for v in node] if isinstance(node, list) else node


def studio_schema() -> dict[str, Any]:
    settings = Settings(
        _env_file=None,
        ENV="dev",
        DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/none",
        REDIS_URL="redis://127.0.0.1:1/0",
        OLLAMA_BASE_URL="http://127.0.0.1:1",
        SECRET_KEY="x" * 40,
        DATA_ROOT="/nonexistent",
    )
    full = create_app(settings).openapi()
    need = permissions()
    paths = {p: _strip(ops) for p, ops in sorted(full["paths"].items()) if p.startswith(PREFIX)}
    for path, ops in paths.items():
        for method, op in ops.items():
            op["x-permission"] = need[method, path]
            if method != "get":
                op.setdefault("parameters", []).append(CSRF)
            op["responses"].pop("422", None)
            op["responses"]["default"] = {
                "description": "An error",
                "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/StudioError"}}
                },
            }
    everything = {**_strip(full["components"]["schemas"]), "StudioError": ERROR}
    wanted: set[str] = set()
    pending: list[Any] = [paths]
    while pending:
        found = set(re.findall(r'"#/components/schemas/([^"]+)"', json.dumps(pending.pop())))
        pending += [everything[n] for n in found - wanted]
        wanted |= found
    return {
        "openapi": full["openapi"],
        "info": {
            "title": "Spasta Studio API",
            "version": "1",
            "description": "See docs/54-studio.md and docs/55-studio-frontend.md.",
        },
        "security": [{"session": []}],
        "paths": paths,
        "components": {
            "schemas": {n: everything[n] for n in sorted(wanted)},
            "securitySchemes": {
                "session": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": settings.session_cookie_name,
                    "description": "The Spasta session; its name depends on the environment.",
                }
            },
        },
    }


def render() -> str:
    return json.dumps(studio_schema(), indent=1, sort_keys=True) + "\n"


def render_mcp() -> str:
    """The tools of scripts/studio_mcp.py, for docs/mcp-studio.json."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import studio_mcp

    return json.dumps(studio_mcp.listing(), indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    if args.out == "-":
        sys.stdout.write(render())
    else:
        Path(args.out).write_text(render())
        MCP_OUT.write_text(render_mcp())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
