"""The trusted in-process plugin executor (docs/platform/EXECUTION_CONTRACT.md).

`execute()` runs ONE attempt of ONE exact plugin version and leaves a durable
`plugins.executions` row for it, whatever happens:

1. version row lookup (exact pin) and idempotency: a finished execution with the same key is
   returned with `replayed=True` and nothing runs again; a `running` row whose deadline passed
   (its process died) is closed as `timed_out/abandoned` first;
2. eligibility (lifecycle, mode, permissions, approval, trust) and the in-process spec's
   checksum against the registered row (code changed without a version bump -> refused);
3. `input_refs` resolution: only `exec:<uuid>[.path]` of a *succeeded* execution in the same
   correlation id and owned by the same user; never a file path or URL;
4. input size limit, input/config validation with the plugin's models;
5. the `running` row is committed BEFORE the handler runs (crash leaves evidence);
6. the sync handler runs in a thread under `asyncio.wait_for(timeout)` with the TraceContext
   bound (an AI call below it is attributed to this execution);
7. output validation, output size limit, artifact drafts -> ai.artifacts (side_effect=artifact),
8. the row is finished in one transaction with status, bounded/redacted output, digest,
   error class/code/safe message, retry eligibility, side effects, resource use and the AI
   calls recorded against this execution id (`python_only = ai_calls == 0`, the at-finish
   snapshot; analytics recompute it from ai.usage). Only a row still `running` is finished:
   if recovery closed it meanwhile, the late result is discarded (nothing persisted, no
   finished hook) and recovery's verdict is returned. Output holding U+0000 (unstorable in
   Postgres) fails as invalid_output/unstorable_output. If the finish transaction itself
   fails, a fresh session closes the row as failed/internal_error/finish_failed.

Exception text is never stored: only class names and PluginError codes/messages (which the
contract requires to be data-free).

A timed-out handler thread cannot be killed in-process; it is abandoned (its result ignored).
Phase 3's sandbox is where hard CPU/memory limits live.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import resource
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.attribution import ai_usage_for
from app.core.config import Settings
from app.core.logging import get_logger
from app.models.ai import Artifact, ArtifactVersion, Usage
from app.models.orch import OrchTask
from app.models.plugins import PluginExecution, PluginVersion
from app.plugins import catalogue as catalogue_mod
from app.plugins import context as trace
from app.plugins.contract import (
    RETRYABLE,
    ErrorClass,
    ExecutionRequest,
    ExecutionResult,
    PermissionContext,
    PluginContext,
    PluginError,
    PluginSpec,
    SideEffect,
    source_checksum,
)
from app.plugins.redact import (
    bounded_preview,
    digest,
    has_nul,
    json_bytes,
    redact,
    redact_text,
    scrub_nul,
)
from app.plugins.registry import check_eligible

log = get_logger(__name__)

# Defaults when no Settings are passed (the same values as app/core/config.py).
DEFAULT_PREVIEW_BYTES = 4096
DEFAULT_STORED_OUTPUT_BYTES = 262_144
STALE_GRACE_SECONDS = 60
TRUNCATED_MARK = "_aureon_truncated"

REF_RE = re.compile(
    r"^exec:(?P<id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"(?:\.(?P<path>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){0,7}))?$"
)
REF_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

Hook = Callable[[AsyncSession, PluginExecution], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Hooks:
    """Called inside the executor's own transactions, so what they write commits atomically
    with the execution row (the orch bridge writes its trace events here)."""

    started: Hook | None = None
    finished: Hook | None = None
    # Phase 3: set by the engine on cancellation or lease loss. The executor stops the
    # workload (in-process: abandons the wait; sandbox: kills the container) and records the
    # execution as `cancelled`.
    cancelled: asyncio.Event | None = None


class ArtifactDraft(BaseModel):
    """What a `side_effect=artifact` plugin returns under `artifact` / `artifacts` (the shape
    of app/plugins/library/reporting.py `report.artifact.draft`: kind, title, content and
    optionally mime, size_bytes, sha256, which must then match the content)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "code", "html", "markdown", "table", "mermaid", "chart", "json", "svg", "document"
    ]
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=1024 * 1024)
    language: str | None = Field(default=None, pattern=r"^[A-Za-z0-9#+._-]{1,40}$")
    mime: str | None = Field(default=None, max_length=100)
    size_bytes: int | None = Field(default=None, ge=0)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _consistent(self) -> ArtifactDraft:
        raw = self.content.encode()
        if len(raw) > 1024 * 1024:
            raise ValueError("an artifact version is at most 1 MB")
        if self.size_bytes is not None and self.size_bytes != len(raw):
            raise ValueError("size_bytes does not match the content")
        if self.sha256 is not None and self.sha256 != hashlib.sha256(raw).hexdigest():
            raise ValueError("sha256 does not match the content")
        return self


class _Failure(Exception):
    def __init__(self, cls: ErrorClass, code: str, message: str = "") -> None:
        super().__init__(code)
        self.cls = cls
        self.code = code[:64]
        self.message = message[:300]


def _now() -> datetime:
    return datetime.now(UTC)


def _safe_message(message: str | None) -> str | None:
    """Every stored error_message: preview-profile redaction, no U+0000, bounded."""
    if not message:
        return None
    return redact_text(message, "preview")[:300] or None


def _status_for(cls: ErrorClass) -> Literal["failed", "timed_out", "refused"]:
    if cls is ErrorClass.timeout:
        return "timed_out"
    if cls in (
        ErrorClass.not_eligible,
        ErrorClass.permission_denied,
        ErrorClass.unresolved_reference,
        ErrorClass.invalid_input,
        ErrorClass.invalid_config,
        ErrorClass.input_too_large,
    ):
        return "refused"
    return "failed"


def _validation_message(exc: ValidationError, model: type[BaseModel]) -> str:
    """Count and top-level field names only (declared by the schema, never values)."""
    names = sorted(
        {
            str(e["loc"][0])
            for e in exc.errors()
            if e.get("loc") and str(e["loc"][0]) in model.model_fields
        }
    )
    tail = f": {', '.join(names)[:200]}" if names else ""
    return f"{exc.error_count()} problem(s){tail}"


def result_from_row(row: PluginExecution, *, replayed: bool = False) -> ExecutionResult:
    started = row.started_at
    finished = row.finished_at or started
    output = row.output
    if output is not None and output.get(TRUNCATED_MARK):
        output = None  # not retained; the digest still identifies it
    return ExecutionResult(
        execution_id=row.id,
        status=row.status if row.status != "running" else "failed",
        output=output,
        output_digest=row.output_digest,
        artifact_refs=list(row.artifact_refs or []),
        started_at=started,
        finished_at=finished,
        duration_ms=row.duration_ms or 0,
        error_class=ErrorClass(row.error_class) if row.error_class else None,
        error_code=row.error_code,
        error_message=row.error_message,
        retry_eligible=row.retry_eligible,
        resource=dict(row.resource or {}),
        side_effects=list(row.side_effects or []),
        python_only=bool(row.python_only) if row.python_only is not None else True,
        replayed=replayed,
    )


# --- AI usage --------------------------------------------------------------------------------


async def ai_usage_ids_for_execution(db: AsyncSession, execution_id: uuid.UUID) -> list[int]:
    """The ai.usage row ids attributed to this execution (for the result). The COUNT stored on
    the row comes from app.ai.attribution.ai_usage_for (same source as every report)."""
    return list(
        await db.scalars(
            select(Usage.id).where(Usage.execution_id == execution_id).order_by(Usage.id)
        )
    )


async def ai_calls_for_execution(db: AsyncSession, execution_id: uuid.UUID) -> int:
    return (await ai_usage_for(db, execution_id=execution_id)).calls


# --- reference resolution ---------------------------------------------------------------------


def parse_exec_ref(ref: str) -> tuple[uuid.UUID, list[str]]:
    m = REF_RE.match(ref)
    if m is None:
        raise _Failure(ErrorClass.unresolved_reference, "malformed_ref")
    path = m.group("path")
    return uuid.UUID(m.group("id")), (path.split(".") if path else [])


def _follow(value: Any, path: list[str]) -> Any:
    cur = value
    for seg in path:
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            raise _Failure(ErrorClass.unresolved_reference, "ref_path_not_found")
    return cur


async def resolve_refs(
    db: AsyncSession,
    refs: dict[str, str],
    *,
    correlation_id: uuid.UUID,
    user_id: uuid.UUID | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, ref in refs.items():
        if not REF_NAME_RE.match(name):
            raise _Failure(ErrorClass.unresolved_reference, "bad_ref_name")
        exec_id, path = parse_exec_ref(ref)
        src = await db.get(PluginExecution, exec_id)
        # One answer for "missing", "another user's" and "another run's": no existence oracle.
        if src is None or src.correlation_id != correlation_id or src.user_id != user_id:
            raise _Failure(ErrorClass.unresolved_reference, "ref_not_found")
        if src.status != "succeeded":
            raise _Failure(ErrorClass.unresolved_reference, "ref_not_succeeded")
        if src.output is None or src.output.get(TRUNCATED_MARK):
            raise _Failure(ErrorClass.unresolved_reference, "ref_output_not_retained")
        out[name] = _follow(src.output, path)
    return out


# --- artifacts --------------------------------------------------------------------------------


def _drafts(output: dict[str, Any]) -> list[tuple[str, int | None, ArtifactDraft]]:
    found: list[tuple[str, int | None, ArtifactDraft]] = []
    single = output.get("artifact")
    if isinstance(single, dict) and "content" in single:
        found.append(("artifact", None, ArtifactDraft.model_validate(single)))
    many = output.get("artifacts")
    if isinstance(many, list):
        for i, d in enumerate(many):
            if isinstance(d, dict) and "content" in d:
                found.append(("artifacts", i, ArtifactDraft.model_validate(d)))
    return found


async def _persist_artifacts(
    db: AsyncSession, output: dict[str, Any], *, user_id: uuid.UUID | None, note: str
) -> tuple[dict[str, Any], list[str]]:
    drafts = _drafts(output)
    if not drafts:
        return output, []
    if user_id is None:
        raise _Failure(ErrorClass.plugin_error, "artifact_without_owner")
    stored = dict(output)
    if "artifacts" in stored and isinstance(stored["artifacts"], list):
        stored["artifacts"] = list(stored["artifacts"])
    refs: list[str] = []
    now = _now()
    for key, idx, d in drafts:
        size = len(d.content.encode())
        art = Artifact(
            id=uuid.uuid4(),
            user_id=user_id,
            kind=d.kind,
            title=d.title,
            language=d.language,
            current_version=1,
            created_at=now,
            updated_at=now,
        )
        db.add(art)
        await db.flush()
        db.add(
            ArtifactVersion(
                artifact_id=art.id,
                version=1,
                content=d.content,
                size=size,
                source="user",
                note=note[:500],
            )
        )
        ref = f"artifact:{art.id}"
        refs.append(ref)
        stub: dict[str, Any] = {
            "kind": d.kind,
            "title": d.title,
            "artifact_ref": ref,
            "size": size,
            "sha256": hashlib.sha256(d.content.encode()).hexdigest(),
        }
        if d.mime:
            stub["mime"] = d.mime
        if idx is None:
            stored[key] = stub
        else:
            stored[key][idx] = stub
    return stored, refs


# --- the executor -----------------------------------------------------------------------------


@dataclass(slots=True)
class _Run:
    output: dict[str, Any] | None = None
    failure: _Failure | None = None
    cpu_ms: int | None = None
    side_effects: list[dict[str, Any]] | None = None


def _call_handler(
    spec: PluginSpec, ctx: PluginContext, inp: BaseModel, cfg: BaseModel
) -> tuple[Any, int | None]:
    """Runs in a worker thread (contextvars copied by asyncio.to_thread)."""
    who = getattr(resource, "RUSAGE_THREAD", None)
    before = resource.getrusage(who) if who is not None else None
    assert spec.handler is not None
    out = spec.handler(ctx, inp, cfg)
    cpu_ms = None
    if before is not None and who is not None:
        after = resource.getrusage(who)
        cpu_ms = int(
            ((after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)) * 1000
        )
    return out, cpu_ms


async def execute(
    db_maker: async_sessionmaker[AsyncSession],
    request: ExecutionRequest,
    *,
    spec: PluginSpec | None = None,
    permission: PermissionContext | None = None,
    settings: Settings | None = None,
    hooks: Hooks | None = None,
) -> ExecutionResult:
    hooks = hooks or Hooks()
    permission = permission or request.permission
    preview_cap = settings.PLUGINS_MAX_INPUT_PREVIEW_BYTES if settings else DEFAULT_PREVIEW_BYTES
    stored_cap = (
        settings.PLUGINS_MAX_STORED_OUTPUT_BYTES if settings else DEFAULT_STORED_OUTPUT_BYTES
    )
    started = _now()
    t0 = time.monotonic()
    ref = f"{request.plugin_id}@{request.plugin_version}"

    # 1. version + idempotency + 2. eligibility + 3/4. inputs (one read transaction)
    async with db_maker() as db:
        row = await db.scalar(
            select(PluginVersion).where(
                PluginVersion.plugin_id == request.plugin_id,
                PluginVersion.version == request.plugin_version,
            )
        )
        if row is None:
            # No version row means no FK target: the refusal is returned (the orch event
            # records it) but cannot be an executions row.
            return ExecutionResult(
                execution_id=request.execution_id,
                status="refused",
                started_at=started,
                finished_at=_now(),
                duration_ms=0,
                error_class=ErrorClass.not_eligible,
                error_code="unknown_plugin_version",
                error_message=_safe_message(f"{ref} is not registered"),
            )
        existing = await db.scalar(
            select(PluginExecution).where(
                PluginExecution.idempotency_key == request.idempotency_key
            )
        )
        if existing is not None:
            return await _replay(db_maker, existing, request, row, hooks, permission)

        failure: _Failure | None = None
        merged: dict[str, Any] = dict(request.inputs)
        if spec is None:
            spec = catalogue_mod.current().get(request.plugin_id, request.plugin_version)
        reasons = check_eligible(row, permission)
        if reasons:
            cls = (
                ErrorClass.permission_denied
                if reasons == ["permission_denied"]
                else ErrorClass.not_eligible
            )
            failure = _Failure(cls, reasons[0], "not eligible: " + ", ".join(reasons))
        elif spec is None or spec.handler is None:
            failure = _Failure(ErrorClass.not_eligible, "no_inproc_handler")
        elif source_checksum(spec) != row.checksum:
            failure = _Failure(
                ErrorClass.not_eligible,
                "checksum_mismatch",
                "code differs from the registered version",
            )
        inp_obj: BaseModel | None = None
        cfg_obj: BaseModel | None = None
        if failure is None and spec is not None:
            try:
                overlap = set(request.inputs) & set(request.input_refs)
                if overlap:
                    raise _Failure(ErrorClass.invalid_input, "input_and_ref_overlap")
                merged.update(
                    await resolve_refs(
                        db,
                        request.input_refs,
                        correlation_id=request.correlation_id,
                        user_id=permission.user_id,
                    )
                )
                size = json_bytes(merged)
                if size > spec.limits.max_input_bytes:
                    raise _Failure(
                        ErrorClass.input_too_large,
                        "input_too_large",
                        f"{size} bytes > {spec.limits.max_input_bytes}",
                    )
                try:
                    inp_obj = spec.input_model.model_validate(merged)
                except ValidationError as exc:
                    raise _Failure(
                        ErrorClass.invalid_input,
                        "validation_failed",
                        _validation_message(exc, spec.input_model),
                    ) from None
                try:
                    cfg_obj = spec.config_model.model_validate(request.config)
                except ValidationError as exc:
                    raise _Failure(
                        ErrorClass.invalid_config,
                        "validation_failed",
                        _validation_message(exc, spec.config_model),
                    ) from None
            except _Failure as f:
                failure = f

    # 5. the execution row, committed before anything runs
    base = {
        "id": request.execution_id,
        "correlation_id": request.correlation_id,
        "workflow_id": request.workflow_id,
        "workflow_version": request.workflow_version,
        "run_id": request.run_id,
        "step_id": request.step_id,
        "plugin_id": request.plugin_id,
        "plugin_version": request.plugin_version,
        "user_id": permission.user_id,
        "idempotency_key": request.idempotency_key,
        "attempt": request.attempt,
        "input_digest": digest(merged),
        "input_refs": scrub_nul(dict(request.input_refs)),
        "input_preview": bounded_preview(merged, preview_cap),
        "config": bounded_preview(request.config, preview_cap),
        "started_at": started,
    }
    async with db_maker() as db:
        if failure is not None:
            values = {
                **base,
                "status": _status_for(failure.cls),
                "error_class": failure.cls.value,
                "error_code": failure.code,
                "error_message": _safe_message(failure.message),
                "retry_eligible": False,
                "finished_at": _now(),
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "python_only": None,
                "ai_calls": 0,
            }
        else:
            values = {**base, "status": "running"}
        won = (
            await db.execute(
                pg_insert(PluginExecution)
                .values(**values)
                .on_conflict_do_nothing(constraint="uq_plugin_executions_idempotency_key")
                .returning(PluginExecution.id)
            )
        ).first()
        if won is None:  # a concurrent call with the same key got there first
            await db.rollback()
            async with db_maker() as db2:
                other = await db2.scalar(
                    select(PluginExecution).where(
                        PluginExecution.idempotency_key == request.idempotency_key
                    )
                )
                assert other is not None
                return await _replay(db_maker, other, request, row, hooks, permission)
        exec_row = await db.get(PluginExecution, request.execution_id)
        assert exec_row is not None
        if failure is not None:
            if hooks.finished:
                await hooks.finished(db, exec_row)
            await db.commit()
            return result_from_row(exec_row)
        if hooks.started:
            await hooks.started(db, exec_row)
        await db.commit()

    # 6. run
    assert spec is not None and inp_obj is not None and cfg_obj is not None
    timeout = min(
        request.timeout_seconds or spec.limits.timeout_seconds, spec.limits.timeout_seconds
    )
    ctx = PluginContext(
        execution_id=request.execution_id,
        correlation_id=request.correlation_id,
        plugin_ref=spec.ref,
    )
    parent = trace.current()
    tctx = trace.TraceContext(
        correlation_id=request.correlation_id,
        workflow_id=request.workflow_id,
        workflow_version=request.workflow_version,
        run_id=request.run_id,
        step_id=request.step_id,
        execution_id=request.execution_id,
        plugin_id=request.plugin_id,
        plugin_version=request.plugin_version,
        agent_id="plugins",
        retry_count=request.attempt - 1,
        parent_event_id=request.parent_event_id,
        ai=parent.ai if parent else None,
    )
    run = _Run()
    with trace.bind(tctx):
        try:
            raw, run.cpu_ms = await asyncio.wait_for(
                asyncio.to_thread(_call_handler, spec, ctx, inp_obj, cfg_obj), timeout
            )
            try:
                validated = spec.output_model.model_validate(
                    raw.model_dump() if isinstance(raw, BaseModel) else raw
                )
            except ValidationError as exc:
                raise _Failure(
                    ErrorClass.invalid_output,
                    "output_contract_violation",
                    _validation_message(exc, spec.output_model),
                ) from None
            out = validated.model_dump(mode="json")
            size = json_bytes(out)
            if size > spec.limits.max_output_bytes:
                raise _Failure(
                    ErrorClass.output_too_large,
                    "output_too_large",
                    f"{size} bytes > {spec.limits.max_output_bytes}",
                )
            run.output = out
        except TimeoutError:
            run.failure = _Failure(ErrorClass.timeout, "timeout", f"exceeded {timeout}s")
        except _Failure as f:
            run.failure = f
        except PluginError as exc:
            run.failure = _Failure(ErrorClass.plugin_error, exc.code, exc.message)
        except Exception as exc:  # class name only: messages can carry data
            run.failure = _Failure(ErrorClass.internal_error, type(exc).__name__)
    run.side_effects = list(ctx.side_effects)
    wall_ms = int((time.monotonic() - t0) * 1000)

    # 7/8. finish in one transaction. If that transaction fails for ANY reason the row must
    # not stay `running`: it is closed as failed/finish_failed in a fresh session.
    try:
        return await _finish(
            db_maker, request, spec, permission, run, hooks,
            wall_ms=wall_ms, timeout_s=timeout, preview_cap=preview_cap, stored_cap=stored_cap,
        )  # fmt: skip
    except Exception as exc:  # class name only: messages can carry data
        log.warning(
            "plugin_execution_finish_failed",
            execution_id=str(request.execution_id),
            plugin=spec.ref,
            error=type(exc).__name__,
        )
        return await _finish_failed(
            db_maker, request, spec, hooks, wall_ms=wall_ms, timeout_s=timeout
        )


async def _finish(
    db_maker: async_sessionmaker[AsyncSession],
    request: ExecutionRequest,
    spec: PluginSpec,
    permission: PermissionContext,
    run: _Run,
    hooks: Hooks,
    *,
    wall_ms: int,
    timeout_s: int,
    preview_cap: int,
    stored_cap: int,
) -> ExecutionResult:
    async with db_maker() as db:
        exec_row = await db.get(
            PluginExecution, request.execution_id, with_for_update=True, populate_existing=True
        )
        assert exec_row is not None
        if exec_row.status != "running":
            # Recovery (lease expiry / stale idempotency hit) already closed this attempt while
            # the handler was still running: its verdict stands. Discard this result, persist
            # nothing (no artifacts), no finished hook (recovery wrote the trace event).
            stored = result_from_row(exec_row)
            await db.rollback()
            log.warning(
                "plugin_execution_late_finish",
                execution_id=str(request.execution_id),
                plugin=spec.ref,
                stored_status=stored.status,
            )
            return stored
        artifact_refs: list[str] = []
        stored_output: dict[str, Any] | None = None
        output_digest: str | None = None
        output_bytes: int | None = None
        if run.failure is None and run.output is not None and has_nul(run.output):
            # Postgres text/JSONB cannot hold U+0000: refuse to store rather than fail the commit.
            run.failure = _Failure(
                ErrorClass.invalid_output,
                "unstorable_output",
                "the output contains a NUL character (U+0000), which cannot be stored",
            )
        if run.failure is None and run.output is not None:
            try:
                data = run.output
                if spec.side_effect is SideEffect.artifact:
                    data, artifact_refs = await _persist_artifacts(
                        db,
                        data,
                        user_id=permission.user_id,
                        note=f"plugin {spec.ref} execution {request.execution_id}",
                    )
                output_digest = digest(data)
                output_bytes = json_bytes(data)
                safe = redact(data, profile="data")
                if output_bytes > stored_cap:
                    stored_output = {
                        TRUNCATED_MARK: True,
                        "bytes": output_bytes,
                        "preview": bounded_preview(data, preview_cap),
                    }
                else:
                    stored_output = safe
            except ValidationError:
                run.failure = _Failure(ErrorClass.invalid_output, "bad_artifact_draft")
                artifact_refs = []
            except _Failure as f:
                run.failure = f
                artifact_refs = []
        ai_ids = await ai_usage_ids_for_execution(db, request.execution_id)
        failure = run.failure
        status: str = "succeeded" if failure is None else _status_for(failure.cls)
        if failure is not None and status == "refused":
            status = "failed"  # it ran: a post-run failure is never a refusal
        exec_row.status = status
        exec_row.output = stored_output if failure is None else None
        exec_row.output_digest = output_digest if failure is None else None
        exec_row.output_bytes = output_bytes if failure is None else None
        exec_row.artifact_refs = artifact_refs if failure is None else []
        exec_row.side_effects = redact(run.side_effects, profile="preview")
        exec_row.error_class = failure.cls.value if failure else None
        exec_row.error_code = failure.code if failure else None
        exec_row.error_message = _safe_message(failure.message) if failure else None
        exec_row.retry_eligible = bool(
            failure and failure.cls in RETRYABLE and spec.retry_eligible and spec.idempotent
        )
        exec_row.resource = {
            "wall_ms": wall_ms,
            **({"cpu_ms": run.cpu_ms} if run.cpu_ms is not None else {}),
            "timeout_seconds": timeout_s,
        }
        exec_row.ai_calls = await ai_calls_for_execution(db, request.execution_id)
        exec_row.python_only = exec_row.ai_calls == 0
        exec_row.finished_at = _now()
        exec_row.duration_ms = wall_ms
        await db.flush()
        if hooks.finished:
            await hooks.finished(db, exec_row)
        await db.commit()
        result = result_from_row(exec_row)
    return replace_result(result, ai_usage_ids=ai_ids)


async def _finish_failed(
    db_maker: async_sessionmaker[AsyncSession],
    request: ExecutionRequest,
    spec: PluginSpec,
    hooks: Hooks,
    *,
    wall_ms: int,
    timeout_s: int,
) -> ExecutionResult:
    """The finish transaction failed: close the row (only if still `running`) as
    failed/internal_error/finish_failed in a FRESH session, then write the finished trace
    event if possible. The attempt is retry-eligible iff the plugin is retry-eligible and
    idempotent (the handler ran; whether its result was good is unknown)."""
    retry = bool(spec.retry_eligible and spec.idempotent)
    now = _now()
    try:
        async with db_maker() as db:
            ai_calls = await ai_calls_for_execution(db, request.execution_id)
            closed = (
                await db.execute(
                    update(PluginExecution)
                    .where(
                        PluginExecution.id == request.execution_id,
                        PluginExecution.status == "running",
                    )
                    .values(
                        status="failed",
                        error_class=ErrorClass.internal_error.value,
                        error_code="finish_failed",
                        error_message=None,
                        retry_eligible=retry,
                        output=None,
                        output_digest=None,
                        output_bytes=None,
                        artifact_refs=[],
                        resource={"wall_ms": wall_ms, "timeout_seconds": timeout_s},
                        ai_calls=ai_calls,
                        python_only=ai_calls == 0,
                        finished_at=now,
                        duration_ms=wall_ms,
                    )
                    .returning(PluginExecution.id)
                    .execution_options(synchronize_session=False)
                )
            ).first()
            await db.commit()
            row = await db.get(PluginExecution, request.execution_id, populate_existing=True)
            assert row is not None
            result = result_from_row(row)
    except Exception as exc:  # the database itself is unavailable: lease recovery closes it
        log.warning(
            "plugin_execution_finish_fallback_failed",
            execution_id=str(request.execution_id),
            plugin=spec.ref,
            error=type(exc).__name__,
        )
        return ExecutionResult(
            execution_id=request.execution_id,
            status="failed",
            started_at=now,
            finished_at=now,
            duration_ms=wall_ms,
            error_class=ErrorClass.internal_error,
            error_code="finish_failed",
            retry_eligible=retry,
        )
    if closed is None:  # recovery closed it first: its verdict stands, no second event
        return result
    if hooks.finished:
        try:
            async with db_maker() as db:
                row = await db.get(PluginExecution, request.execution_id)
                assert row is not None
                await hooks.finished(db, row)
                await db.commit()
        except Exception as exc:
            log.warning(
                "plugin_execution_finished_event_failed",
                execution_id=str(request.execution_id),
                error=type(exc).__name__,
            )
    return result


def replace_result(result: ExecutionResult, **changes: Any) -> ExecutionResult:
    return result.model_copy(update=changes)


async def _replay(
    db_maker: async_sessionmaker[AsyncSession],
    existing: PluginExecution,
    request: ExecutionRequest,
    row: PluginVersion,
    hooks: Hooks,
    permission: PermissionContext,
) -> ExecutionResult:
    """Same idempotency key again: return the recorded attempt, never run twice."""
    now = _now()
    if (
        existing.plugin_id != request.plugin_id
        or existing.plugin_version != request.plugin_version
        or existing.user_id != permission.user_id
    ):
        return ExecutionResult(
            execution_id=existing.id,
            status="refused",
            started_at=now,
            finished_at=now,
            duration_ms=0,
            error_class=ErrorClass.not_eligible,
            error_code="idempotency_conflict",
            error_message="this idempotency key belongs to another execution",
        )
    if existing.status == "running":
        deadline = existing.started_at + timedelta(
            seconds=row.timeout_seconds + STALE_GRACE_SECONDS
        )
        if deadline > now:
            return ExecutionResult(
                execution_id=existing.id,
                status="refused",
                started_at=existing.started_at,
                finished_at=now,
                duration_ms=0,
                error_class=ErrorClass.not_eligible,
                error_code="execution_in_progress",
            )
        async with db_maker() as db:
            closed = await abandon_running(db, execution_ids=[existing.id], now=now)
            if closed and hooks.finished:
                await hooks.finished(db, closed[0])
            await db.commit()
            row2 = await db.get(PluginExecution, existing.id, populate_existing=True)
            assert row2 is not None
            return result_from_row(row2, replayed=True)
    return result_from_row(existing, replayed=True)


async def abandon_running(
    db: AsyncSession,
    *,
    execution_ids: list[uuid.UUID] | None = None,
    step_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> list[PluginExecution]:
    """Close `running` executions whose process died (timed_out / worker_lost). Used by the
    executor for a stale idempotency hit and by orch lease recovery for a lost step."""
    now = now or _now()
    conds = [PluginExecution.status == "running"]
    if execution_ids is not None:
        conds.append(PluginExecution.id.in_(execution_ids))
    if step_id is not None:
        conds.append(PluginExecution.step_id == step_id)
    rows = list(
        await db.scalars(
            select(PluginExecution)
            .where(*conds)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    for r in rows:
        pv = (
            await db.execute(
                select(PluginVersion.retry_eligible, PluginVersion.idempotent).where(
                    PluginVersion.plugin_id == r.plugin_id,
                    PluginVersion.version == r.plugin_version,
                )
            )
        ).first()
        r.status = "timed_out"
        r.error_class = ErrorClass.timeout.value
        r.error_code = "worker_lost"
        r.error_message = "the executing process stopped before finishing"
        r.retry_eligible = bool(pv and pv[0] and pv[1])
        r.finished_at = now
        r.duration_ms = int((now - r.started_at).total_seconds() * 1000)
        r.ai_calls = await ai_calls_for_execution(db, r.id)
        r.python_only = r.ai_calls == 0
    await db.flush()
    return rows


async def latest_for_step(
    db: AsyncSession, step_id: uuid.UUID, attempt: int
) -> PluginExecution | None:
    row: PluginExecution | None = await db.scalar(
        select(PluginExecution)
        .where(PluginExecution.step_id == step_id, PluginExecution.attempt == attempt)
        .order_by(PluginExecution.started_at.desc())
        .limit(1)
    )
    return row


# --- retention --------------------------------------------------------------------------------


async def purge_old_executions(
    db: AsyncSession, now: datetime | None = None, *, retention_days: int | None = None
) -> int:
    """Delete finished executions older than the retention whose run (if any) is finished.
    Retention defaults to Settings.PLUGINS_EXECUTION_RETENTION_DAYS (180). Scheduler-ready
    (not wired into app/workers/scheduler TASKS in Phase 2). Caller commits."""
    if retention_days is None:
        from app.core.config import get_settings

        retention_days = get_settings().PLUGINS_EXECUTION_RETENTION_DAYS
    now = now or _now()
    cutoff = now - timedelta(days=retention_days)
    finished_runs = select(OrchTask.id).where(
        OrchTask.status.in_(("succeeded", "failed", "cancelled"))
    )
    res = await db.execute(
        delete(PluginExecution)
        .where(
            PluginExecution.status != "running",
            PluginExecution.finished_at.is_not(None),
            PluginExecution.finished_at < cutoff,
            or_(PluginExecution.run_id.is_(None), PluginExecution.run_id.in_(finished_runs)),
        )
        .returning(PluginExecution.id)
    )
    return len(res.all())


__all__ = [
    "ArtifactDraft",
    "Hooks",
    "abandon_running",
    "execute",
    "latest_for_step",
    "purge_old_executions",
    "result_from_row",
]
