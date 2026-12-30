"""Pictures by OpenAI for a project: one request, one job, one payment (docs/54-studio.md).

A picture is asked for with a prompt and, if wanted, pictures of the project to work from. What
was asked is fingerprinted: the same request returns the pictures it made before, unless a new
variation is wanted. The most it can cost is reserved twice before the call: in Studio's creative
budgets and in Aureon's own AI ledger (ai.usage). The call is never repeated by itself; when its
end is unknown the money stays reserved and a person decides.
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.budget import BudgetExceeded, PgUsageStore, Settlement, month_start
from app.ai.providers.openai import ImageError, Images, create_images, image_cost
from app.core.config import Settings
from app.models.studio import StudioAsset, StudioCreativeRun, StudioJob
from app.plugins.context import AiNecessity, AiPurpose, ai_purpose
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import creative, jobs, projects
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.files import StudioFiles, write_new
from app.studio.run import Cancelled, JobRun, NeedsReview, Outcome
from app.studio.settings import StudioSettings

MAX_OPEN = 10
MAX_REFERENCES = 8
MAX_REFERENCE_BYTES = 15 * 1024 * 1024
REFERENCE_TYPES = ("image/png", "image/jpeg", "image/webp")
SECONDS = 600


def available(settings: Settings, studio: StudioSettings) -> str | None:
    """Why no picture can be made, or None."""
    if studio.STUDIO_IMAGE_BUDGET_USD <= 0 or studio.STUDIO_IMAGE_MAX_USD_EACH <= 0:
        return "images_disabled"
    if not settings.openai_key or not models(settings, studio):
        return "ai_not_configured"
    return None


def models(settings: Settings, studio: StudioSettings) -> list[str]:
    """Only models with a price: without one there is no budget control."""
    return [m for m in studio.STUDIO_IMAGE_MODELS if settings.model_price("openai", m) is not None]


async def used(db: AsyncSession, brand: str | None = None) -> Decimal:
    """This month's cost of pictures, of all brands or one."""
    where = [StudioCreativeRun.kind == "image", StudioCreativeRun.created_at >= month_start()]
    if brand is not None:
        where.append(StudioCreativeRun.brand_id == brand)
    q = select(func.coalesce(func.sum(creative.COST), 0))
    q = q.join(StudioJob, StudioJob.id == StudioCreativeRun.job_id).where(*where)
    return Decimal(await db.scalar(q) or 0)


async def request(
    db: AsyncSession, settings: Settings, studio: StudioSettings, *, brand: str, pid: str,
    actor: uuid.UUID, body: dict[str, Any],
) -> tuple[StudioCreativeRun, StudioJob, bool]:  # fmt: skip
    """(run, job, created) in the caller's transaction."""
    why = available(settings, studio)
    if why == "images_disabled":
        raise StudioError(409, why, "Making pictures is switched off.")
    if why:
        raise StudioError(409, why, "OpenAI has no key or no priced picture model in Aureon.")
    model = body["model"] or models(settings, studio)[0]
    if model not in models(settings, studio):
        raise StudioError(422, "model_not_allowed", "This model is not on the list.")
    await projects.get_project(db, brand, pid, active=True)
    assets = await projects.get_assets(db, brand, pid)
    refs = list(dict.fromkeys(body["asset_ids"]))
    for a in refs:
        if a not in assets:
            raise StudioError(404, "asset_not_found", f"Asset {a} is not here.")
        if (
            assets[a].media_type not in REFERENCE_TYPES
            or assets[a].bytes > MAX_REFERENCE_BYTES
            or not assets[a].available
        ):
            raise StudioError(
                422, "unsupported_file", f"{a} is not a PNG, JPEG or WebP picture up to 15 MB."
            )
    asked = {
        "prompt": body["prompt"].strip(), "count": body["count"], "size": body["size"],
        "quality": body["quality"], "background": body["background"], "asset_ids": refs,
        "role": body["role"],
    }  # fmt: skip
    # The pictures' content counts, not their ids.
    key = hash_obj([model, {**asked, "asset_ids": [assets[a].sha256 for a in refs]}])
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('studio.creative'))"))
    if not body["again"]:
        before = await _made(db, brand, pid, key)
        if before is not None:
            return *before, False
    most = studio.STUDIO_IMAGE_MAX_USD_EACH * body["count"]
    job, created = await jobs.submit(
        db, brand=brand, project_id=pid, kind="image",
        payload={"key": key, "reason": body["reason"], "again": body["again"]},
        idempotency_key=body["idempotency_key"], created_by=actor, max_open=MAX_OPEN,
        max_attempts=1, on_lease_loss="review",
    )  # fmt: skip
    if not created:
        run = await db.scalar(select(StudioCreativeRun).where(StudioCreativeRun.job_id == job.id))
        assert run is not None  # written with its job
        return run, job, False
    await creative.require_budget(db, studio, brand, most)
    spent = await used(db)
    if spent + most > studio.STUDIO_IMAGE_BUDGET_USD:
        raise StudioError(
            409, "budget_exceeded",
            f"${most} does not fit the picture budget: ${spent:.2f} of "
            f"${studio.STUDIO_IMAGE_BUDGET_USD:.2f} is used or reserved this month.",
        )  # fmt: skip
    run = StudioCreativeRun(
        brand_id=brand, project_id=pid, job_id=job.id, kind="image", reason=body["reason"],
        request={**asked, "key": key}, model=model, max_turns=1, max_seconds=SECONDS,
        max_cost_usd=most, requested_by=actor,
    )  # fmt: skip
    db.add(run)
    await db.flush()
    await db.refresh(run)
    return run, job, True


async def _made(
    db: AsyncSession, brand: str, pid: str, key: str
) -> tuple[StudioCreativeRun, StudioJob] | None:
    """An open or finished run of the same request whose pictures still exist."""
    rows = await db.execute(
        select(StudioCreativeRun, StudioJob)
        .join(StudioJob, StudioJob.id == StudioCreativeRun.job_id)
        .where(
            StudioCreativeRun.brand_id == brand, StudioCreativeRun.project_id == pid,
            StudioCreativeRun.kind == "image",
            StudioCreativeRun.request["key"].astext == key,
            StudioJob.status.in_((*jobs.OPEN, "succeeded")),
        )
        .order_by(StudioCreativeRun.created_at.desc())
    )  # fmt: skip
    assets = await projects.get_assets(db, brand, pid)
    for run, job in rows:
        made = (job.result or {}).get("assets", [])
        if job.status != "succeeded" or (
            made and all(a in assets and assets[a].available for a in made)
        ):
            return run, job
    return None


# --- running ---------------------------------------------------------------------------------


async def run_image(run: JobRun) -> Outcome:
    async with run.maker() as db:
        row = await db.scalar(
            select(StudioCreativeRun).where(StudioCreativeRun.job_id == run.job.id)
        )
        assert row is not None  # written with its job
        assets = await projects.get_assets(db, row.brand_id, str(row.project_id))
        db.expunge_all()
    if row.state != "reserved":  # another worker sent it and nobody saw the answer
        raise NeedsReview("outcome_unknown", "This picture may have been made and paid for.")
    if available(run.settings, run.studio) or row.model not in models(run.settings, run.studio):
        raise StudioError(409, "images_disabled", "Making pictures is switched off.")
    r = row.request
    refs = [assets[a] for a in r["asset_ids"] if a in assets]
    if len(refs) != len(r["asset_ids"]):
        raise StudioError(409, "asset_changed", "A picture to work from is gone.")
    references = await asyncio.to_thread(_references, run.files, refs)
    # What will be written must fit before it is paid for.
    await asyncio.to_thread(run.files.require_space, 50 * 1024 * 1024 * r["count"])
    run.check()
    ledger = PgUsageStore(run.maker)
    try:
        with ai_purpose(AiPurpose.other, AiNecessity.user_requested):
            entry = await ledger.reserve(
                run.settings, agent="studio:image", budget="studio", model=row.model,
                estimate=row.max_cost_usd, conversation_id=None, provider="openai",
            )  # fmt: skip
    except BudgetExceeded as exc:
        raise StudioError(409, "budget_exceeded", str(exc)) from None
    if run.stop.is_set() or not await creative.mark(
        run, row, "reserved", state="started", started_at=func.now()
    ):
        await ledger.settle(entry, Settlement(outcome="refused", error="cancelled"))
        raise Cancelled
    run.progress = 10
    # From here on it may be billed: a cancelled job waits for the answer it has paid for.
    fields = {
        "model": row.model, "prompt": r["prompt"], "n": r["count"], "size": r["size"],
        "quality": r["quality"], "background": r["background"], "output_format": "png",
    }  # fmt: skip
    try:
        made = await create_images(run.settings, fields, references, run.transport)
    except ImageError as exc:
        await _settle(run, row, ledger, entry, None, exc)
        if exc.code == "no_answer":
            raise NeedsReview("outcome_unknown", exc.message) from None
        raise StudioError(422, exc.code, exc.message) from None
    await _settle(run, row, ledger, entry, made, None)
    run.progress = 80
    return await _keep(run, row, made)


def _references(files: StudioFiles, rows: list[StudioAsset]) -> list[tuple[str, bytes, str]]:
    out = []
    for n, a in enumerate(rows):
        files.verify(a)
        suffix = Path(a.path).suffix
        out.append((f"{n}{suffix}", files.read(a.path, MAX_REFERENCE_BYTES), a.media_type))
    return out


async def _settle(
    run: JobRun, row: StudioCreativeRun, ledger: PgUsageStore, entry: int,
    made: Images | None, failed: ImageError | None,
) -> None:  # fmt: skip
    usage = made.usage if made else None
    cost = image_cost(run.settings, row.model, usage)
    if failed is not None and failed.cost == "none":
        cost = Decimal(0)
    unseen = failed is not None and failed.code == "no_answer"
    await creative.mark(
        run, row, "started", state="ended", ended_at=func.now(), cost_usd=cost,
        outcome="unknown" if unseen else "error" if failed else "ok",
        input_tokens=usage.input_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        response_model=(made.model or "")[:64] or None if made else None,
        error=failed.code if failed else None,
    )  # fmt: skip
    # An unknown cost stays in the ledger as the most it can be.
    await ledger.settle(
        entry,
        Settlement(
            outcome="error" if failed else "ok", error=failed.code if failed else None,
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            cost_usd=row.max_cost_usd if cost is None else cost,
            request_id=made.request_id if made else None,
            response_model=made.model if made else None,
            tokens_known=usage is not None, cost_known=cost is not None,
        ),
    )  # fmt: skip


async def _keep(run: JobRun, row: StudioCreativeRun, made: Images) -> Outcome:
    """Register the pictures. Each one is probed like any upload."""
    brand, pid = row.brand_id, str(row.project_id)
    new: list[StudioAsset] = []
    for n, data in enumerate(made.pictures[: row.request["count"]], 1):
        aid = f"img-{row.id.hex[:12]}-{n}"
        path = f"generated/{brand}/{pid}/{aid}.png"
        target = run.files.root / path

        def write(target: Path = target, data: bytes = data) -> None:
            target.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
            write_new(target, data)

        await asyncio.to_thread(write)
        try:
            facts = await run.tools.probe(run.files.path(path), "image/png")
        except StudioError as exc:
            if exc.status >= 500:  # paid for: keep the file, a person registers it
                raise NeedsReview("not_registered", f"The picture is in {path}.") from None
            target.unlink()
            continue
        kept = await asyncio.to_thread(run.files.hash, path)
        new.append(
            StudioAsset(
                brand_id=brand, project_id=pid, id=aid, path=path, role=row.request["role"],
                origin="generated", media_type="image/png", sha256=kept.sha256,
                bytes=kept.identity.size, mtime_ns=kept.identity.mtime_ns,
                inode=kept.identity.inode, attribution="",
                license=f"Made for this project with OpenAI {made.model or row.model}",
                meta={"creativeRun": str(row.id), "media": facts, "aiGenerated": True},
                created_by=run.job.created_by,
            )
        )  # fmt: skip
    if not new:
        raise StudioError(422, "creative_failed", "OpenAI's answer had no usable picture.")

    async def apply(db: AsyncSession) -> dict[str, Any]:
        await projects.get_project(db, brand, pid, lock=True)
        db.add_all(new)
        audit.record(
            db, "studio.images_made", ClientInfo(), actor_user_id=run.job.created_by,
            details={"brand": brand, "project": pid, "job": str(run.job.id),
                     "assets": [a.id for a in new]},
        )  # fmt: skip
        return {"assets": [a.id for a in new]}

    return Outcome({}, apply)
