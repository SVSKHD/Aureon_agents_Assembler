#!/usr/bin/env python3
"""Import licensed tracks from DATA_ROOT/music/inbox using a JSON or CSV manifest (admin CLI).

An administrator downloads each track on the provider's own site, under its licence, places
the files in DATA_ROOT/music/inbox and lists them in a manifest with their metadata and
licence evidence (docs/music-import-manifest.example.json). Nothing is downloaded here.

Inside the API or worker container (which has the DB network, DATA_ROOT and .env):

    docker compose exec api python scripts/music_import.py /data/music/inbox/manifest.json
    docker compose exec api python scripts/music_import.py manifest.csv --dry-run

Manifest rows: "file" (a plain file name in the inbox) plus every TrackMetadataIn field.
JSON: a list of objects (or {"tracks": [...]}); licence_evidence is a nested object.
CSV: one column per field; licence evidence as licence_evidence.<field> columns; lists
(moods, categories, tags) separated by ";"; booleans true/false/yes/no/1/0.

Each row is imported as an administrator (shared by default) through LibraryService.ingest
and committed on its own; the worker then validates, analyses and previews pending tracks.
--dry-run validates metadata and checks the inbox file without storing anything.
Exit code: 0 when no row was refused, 1 otherwise, 2 for an unreadable manifest.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.music import providers, storage
from app.music.contracts import MusicError, Viewer
from app.music.library import LibraryService
from app.schemas.music import TrackMetadataIn

ADMIN = Viewer(client_id=None, client_slug=None, scopes=frozenset({"music:admin"}))
_LISTS = {"moods", "categories", "tags"}
_BOOLS = {"commercial_use", "attribution_required", "rights_confirmed", "instrumental"}
_TRUE = {"true", "yes", "1", "y"}
_FALSE = {"false", "no", "0", "n"}


class ManifestError(ValueError):
    pass


@dataclass(slots=True)
class Row:
    line: int
    file: str
    data: dict[str, Any]


@dataclass(slots=True)
class Outcome:
    line: int
    file: str
    result: str  # created | duplicate | valid | refused
    detail: str


def _csv_value(key: str, raw: str) -> Any:
    v = raw.strip()
    if v == "":
        return None
    if key in _LISTS:
        return [p.strip() for p in v.split(";") if p.strip()]
    if key in _BOOLS:
        if v.lower() in _TRUE:
            return True
        if v.lower() in _FALSE:
            return False
        raise ManifestError(f"{key}: not a boolean: {raw!r}")
    if key in {"bpm", "energy"}:
        return float(v)
    return v


def _from_csv(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rec in csv.DictReader(text.splitlines()):
        row: dict[str, Any] = {}
        evidence: dict[str, Any] = {}
        for key, raw in rec.items():
            if key is None or raw is None:
                continue
            key = key.strip()
            if key.startswith("licence_evidence."):
                val = _csv_value(key, raw)
                if val is not None:
                    evidence[key.split(".", 1)[1]] = val
                continue
            val = _csv_value(key, raw)
            if val is not None:
                row[key] = val
        if evidence:
            row["licence_evidence"] = evidence
        out.append(row)
    return out


def parse_manifest(path: Path) -> list[Row]:
    text = path.read_text(encoding="utf-8")
    records: list[Any]
    if path.suffix.lower() == ".csv":
        records = _from_csv(text)
    else:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            loaded = loaded.get("tracks")
        if not isinstance(loaded, list):
            raise ManifestError('a JSON manifest is a list of rows or {"tracks": [...]}')
        records = loaded
    rows: list[Row] = []
    for i, rec in enumerate(records, start=1):
        if not isinstance(rec, dict):
            raise ManifestError(f"row {i}: not an object")
        data = {k: v for k, v in rec.items() if not str(k).startswith("_")}  # _comment etc.
        file = data.pop("file", None)
        if not isinstance(file, str) or not file.strip():
            raise ManifestError(f"row {i}: 'file' (a file name in the inbox) is required")
        rows.append(Row(i, file.strip(), data))
    return rows


def check_row(settings: Settings, row: Row) -> tuple[TrackMetadataIn | None, str | None]:
    """(metadata, None) when the row may be imported, else (None, reason)."""
    try:
        meta = TrackMetadataIn.model_validate(row.data)
    except ValidationError as exc:
        errs = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        return None, f"invalid metadata: {errs}"
    problems = providers.validate_metadata(meta)
    if problems:
        return None, "; ".join(problems)
    if storage.inbox_file(settings, row.file) is None:
        return None, "inbox_file_not_found: no such file in DATA_ROOT/music/inbox"
    return meta, None


async def import_rows(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    rows: Sequence[Row],
    *,
    dry_run: bool = False,
    viewer: Viewer = ADMIN,
) -> list[Outcome]:
    out: list[Outcome] = []
    for row in rows:
        meta, reason = check_row(settings, row)
        if meta is None:
            out.append(Outcome(row.line, row.file, "refused", reason or "refused"))
            continue
        if dry_run:
            out.append(Outcome(row.line, row.file, "valid", "metadata and file look fine"))
            continue
        try:
            async with maker() as db:
                svc = LibraryService(db, settings)
                staged, sha, size = await svc.stage_inbox(row.file)
                track, created = await svc.ingest(staged, sha, size, meta, viewer)
                await db.commit()
        except MusicError as exc:
            out.append(Outcome(row.line, row.file, "refused", f"{exc.code}: {exc.message}"))
            continue
        result = "created" if created else "duplicate"
        detail = f"track {track.id} ({track.status})"
        out.append(Outcome(row.line, row.file, result, detail))
    return out


def summary(outcomes: Sequence[Outcome]) -> dict[str, int]:
    counts = {"created": 0, "duplicate": 0, "valid": 0, "refused": 0}
    for o in outcomes:
        counts[o.result] += 1
    return counts


async def _main(manifest: Path, dry_run: bool) -> int:
    from app.core.config import get_settings
    from app.db.session import build_engine, build_sessionmaker

    settings = get_settings()
    try:
        rows = parse_manifest(manifest)
    except (OSError, ValueError) as exc:
        print(f"cannot read manifest: {exc}", file=sys.stderr)
        return 2
    storage.ensure_dirs(settings)
    engine = build_engine(settings)
    try:
        outcomes = await import_rows(build_sessionmaker(engine), settings, rows, dry_run=dry_run)
    finally:
        await engine.dispose()
    for o in outcomes:
        print(f"row {o.line} {o.file}: {o.result.upper()} {o.detail}")
    counts = summary(outcomes)
    print(
        ("dry run: " if dry_run else "")
        + ", ".join(f"{k} {v}" for k, v in counts.items() if v or k == "refused")
        + f" (of {len(outcomes)})"
    )
    return 1 if counts["refused"] else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Import licensed tracks from DATA_ROOT/music/inbox using a manifest."
    )
    parser.add_argument("manifest", type=Path, help="JSON or CSV manifest")
    parser.add_argument("--dry-run", action="store_true", help="validate only; store nothing")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_main(args.manifest, args.dry_run)))
