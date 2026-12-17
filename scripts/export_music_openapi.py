"""Write the OpenAPI document of the Aureon Music machine API only (docs/46-music.md).

    python scripts/export_music_openapi.py                    # -> docs/openapi-music.json
    python scripts/export_music_openapi.py --out -            # stdout

Builds the app with placeholder settings (nothing is connected, no secret is read), takes the
app's own OpenAPI schema, keeps the /api/v1/music paths except the admin routes, and keeps only
the component schemas those paths reference (transitively). It adds the API-key bearer security
scheme, which the route dependency enforces but FastAPI cannot describe by itself; the public
signed download route is marked as needing no key.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]

PREFIX = "/api/v1/music"
ADMIN_PREFIX = "/api/v1/music/admin"
PUBLIC_PATHS = {"/api/v1/music/renders/{job_id}/file"}
REF = "#/components/schemas/"
SECURITY_SCHEME = {
    "type": "http",
    "scheme": "bearer",
    "description": (
        "A music API key (`amk_...`) issued by an Aureon administrator, or an Aureon "
        "orchestrator token carrying music:* scopes. Each operation's description names the "
        "scope it needs; missing scope is 403 `insufficient_scope`."
    ),
}


def _refs(node: Any, out: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(REF):
            out.add(ref.removeprefix(REF))
        for v in node.values():
            _refs(v, out)
    elif isinstance(node, list):
        for v in node:
            _refs(v, out)


def music_schema(full: dict[str, Any]) -> dict[str, Any]:
    paths = {
        p: ops
        for p, ops in full["paths"].items()
        if p.startswith(PREFIX) and not p.startswith(ADMIN_PREFIX)
    }
    for path, ops in paths.items():
        for op in ops.values():
            op["security"] = [] if path in PUBLIC_PATHS else [{"musicApiKey": []}]
    all_schemas: dict[str, Any] = full.get("components", {}).get("schemas", {})
    wanted: set[str] = set()
    _refs(paths, wanted)
    pending = list(wanted)
    while pending:
        name = pending.pop()
        found: set[str] = set()
        _refs(all_schemas.get(name, {}), found)
        for n in found - wanted:
            wanted.add(n)
            pending.append(n)
    return {
        "openapi": full["openapi"],
        "info": {
            "title": "Aureon Music API",
            "version": full.get("info", {}).get("version", "1"),
            "description": (
                "Licensed music library, recommendations and CPU FFmpeg renders for external "
                "applications. See docs/46-music.md and docs/47-aquakart-music-integration.md."
            ),
        },
        "paths": dict(sorted(paths.items())),
        "components": {
            "schemas": {n: all_schemas[n] for n in sorted(wanted) if n in all_schemas},
            "securitySchemes": {"musicApiKey": SECURITY_SCHEME},
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "docs" / "openapi-music.json"))
    args = ap.parse_args()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        ENV="dev",
        DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/none",
        REDIS_URL="redis://127.0.0.1:1/0",
        OLLAMA_BASE_URL="http://127.0.0.1:1",
        SECRET_KEY="x" * 40,
        DATA_ROOT="/nonexistent",
    )
    schema = music_schema(create_app(settings).openapi())
    text = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
