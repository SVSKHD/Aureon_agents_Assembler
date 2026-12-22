# ruff: noqa: F811  (the shared `pctx` fixture is imported, then requested by name)
"""The in-process executor against the database: validation, limits, timeout, replay,
reference security, redaction of everything stored, artifacts, AI attribution count,
abandoned executions and retention."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update

from app.models.ai import Artifact, ArtifactVersion, Usage
from app.models.plugins import PluginExecution
from app.plugins import catalogue, executor
from app.plugins import context as trace
from app.plugins.contract import ErrorClass, ExecutionRequest, PermissionContext
from tests import test_plugins_kit as kit
from tests.test_plugins_kit import Ctx, pctx  # noqa: F401  (fixture)

pytestmark = pytest.mark.db


def _req(ctx: Ctx, ref: str, *, user: uuid.UUID | None = None, corr: uuid.UUID | None = None,
         key: str | None = None, **kw: Any) -> ExecutionRequest:  # fmt: skip
    pid, ver = ref.split("@")
    return ExecutionRequest(
        correlation_id=corr or uuid.uuid4(),
        plugin_id=pid,
        plugin_version=ver,
        permission=PermissionContext(
            user_id=user or ctx.user_id, scopes=frozenset({"agents:read"})
        ),
        idempotency_key=key or f"k-{uuid.uuid4()}",
        **kw,
    )


async def _row(ctx: Ctx, eid: uuid.UUID) -> PluginExecution:
    async with ctx.maker() as db:
        row = await db.get(PluginExecution, eid)
        assert row is not None
        return row


async def test_success_is_recorded_python_only(pctx: Ctx) -> None:
    r = await executor.execute(
        pctx.maker,
        _req(pctx, "test.text.upper@1.0.0", inputs={"text": "hi"}, config={"prefix": ">"}),
        settings=pctx.settings,
    )
    assert r.status == "succeeded" and r.output == {"text": ">HI", "length": 3}
    assert r.python_only and not r.replayed and r.output_digest
    row = await _row(pctx, r.execution_id)
    assert row.status == "succeeded" and row.python_only is True and row.ai_calls == 0
    assert row.input_preview == {"text": "hi"} and row.config == {"prefix": ">"}
    assert row.resource["wall_ms"] >= 0 and row.finished_at is not None


async def test_invalid_input_and_config_are_refused_and_recorded(pctx: Ctx) -> None:
    bad_in = await executor.execute(
        pctx.maker, _req(pctx, "test.text.upper@1.0.0", inputs={"txt": 1}), settings=pctx.settings
    )
    assert bad_in.status == "refused" and bad_in.error_class is ErrorClass.invalid_input
    assert bad_in.error_message and "problem" in bad_in.error_message
    bad_cfg = await executor.execute(
        pctx.maker,
        _req(pctx, "test.text.upper@1.0.0", inputs={"text": "a"}, config={"nope": 1}),
        settings=pctx.settings,
    )
    assert bad_cfg.error_class is ErrorClass.invalid_config
    for r in (bad_in, bad_cfg):
        assert (await _row(pctx, r.execution_id)).status == "refused"


async def test_failures_are_classified_without_exception_text(pctx: Ctx) -> None:
    dom = await executor.execute(
        pctx.maker, _req(pctx, "test.fail.domain@1.0.0", inputs={"text": "x"})
    )
    assert (dom.status, dom.error_class, dom.error_code) == (
        "failed", ErrorClass.plugin_error, "empty_text"
    )  # fmt: skip
    crash = await executor.execute(
        pctx.maker, _req(pctx, "test.fail.crash@1.0.0", inputs={"text": "hunter2"})
    )
    assert crash.error_class is ErrorClass.internal_error and crash.error_code == "RuntimeError"
    assert crash.retry_eligible  # idempotent + retry-eligible plugin, retryable class
    row = await _row(pctx, crash.execution_id)
    assert "hunter2" not in str(row.error_message) and "password" not in str(row.error_message)
    out = await executor.execute(
        pctx.maker, _req(pctx, "test.bad.output@1.0.0", inputs={"text": "x"})
    )
    assert out.error_class is ErrorClass.invalid_output and not out.retry_eligible


async def test_size_limits(pctx: Ctx) -> None:
    big_in = await executor.execute(
        pctx.maker, _req(pctx, "test.big.output@1.0.0", inputs={"text": "x" * 500})
    )
    assert big_in.error_class is ErrorClass.input_too_large and big_in.status == "refused"
    big_out = await executor.execute(
        pctx.maker, _req(pctx, "test.big.output@1.0.0", inputs={"text": "abcde"})
    )
    assert big_out.error_class is ErrorClass.output_too_large
    # Under the plugin limit but over the stored-output cap: digest + preview only.
    small_store = pctx.settings.model_copy(update={"PLUGINS_MAX_STORED_OUTPUT_BYTES": 1024})
    kept = await executor.execute(
        pctx.maker,
        _req(pctx, "test.big.output@1.0.0", inputs={"text": "ab"}),
        settings=small_store,
    )
    assert kept.status == "succeeded" and kept.output is None and kept.output_digest
    row = await _row(pctx, kept.execution_id)
    assert row.output is not None and row.output[executor.TRUNCATED_MARK] is True
    assert row.output_bytes is not None and row.output_bytes > 1024


async def test_timeout_is_enforced(pctx: Ctx) -> None:
    r = await executor.execute(
        pctx.maker, _req(pctx, "test.slow.sleep@1.0.0", inputs={"seconds": 3})
    )
    assert r.status == "timed_out" and r.error_class is ErrorClass.timeout
    assert r.duration_ms < 2900 and r.retry_eligible


async def test_same_key_replays_without_running_again(pctx: Ctx) -> None:
    corr = uuid.uuid4()
    req = _req(pctx, "test.flaky.count@1.0.0", inputs={"text": "replay"}, corr=corr, key="same")
    first = await executor.execute(pctx.maker, req)
    assert first.status == "failed"  # the flaky plugin fails on its first call
    again = await executor.execute(
        pctx.maker, req.model_copy(update={"execution_id": uuid.uuid4()})
    )
    assert again.replayed and again.execution_id == first.execution_id
    assert again.status == "failed" and kit.FLAKY_CALLS["replay"] == 1  # not re-run
    # a new attempt key runs again
    retry = await executor.execute(
        pctx.maker, req.model_copy(update={"execution_id": uuid.uuid4(), "idempotency_key": "s2"})
    )
    assert retry.status == "succeeded" and kit.FLAKY_CALLS["replay"] == 2


async def test_concurrent_same_key_runs_once(pctx: Ctx) -> None:
    req = _req(pctx, "test.text.count@1.0.0", inputs={"text": "a b"}, key="race-key")
    results = await asyncio.gather(
        *(
            executor.execute(pctx.maker, req.model_copy(update={"execution_id": uuid.uuid4()}))
            for _ in range(5)
        )
    )
    async with pctx.maker() as db:
        rows = list(
            await db.scalars(
                select(PluginExecution).where(PluginExecution.idempotency_key == "race-key")
            )
        )
    assert len(rows) == 1
    assert {r.execution_id for r in results if r.status == "succeeded"} <= {rows[0].id}


async def test_refs_resolve_only_within_the_same_run_and_owner(pctx: Ctx) -> None:
    corr = uuid.uuid4()
    src = await executor.execute(
        pctx.maker, _req(pctx, "test.text.upper@1.0.0", inputs={"text": "a b c"}, corr=corr)
    )
    ok = await executor.execute(
        pctx.maker,
        _req(pctx, "test.text.count@1.0.0", input_refs={"text": f"exec:{src.execution_id}.text"},
             corr=corr),
    )  # fmt: skip
    assert ok.status == "succeeded" and ok.output == {"words": 3}

    async def refused(**kw: Any) -> str | None:
        r = await executor.execute(pctx.maker, _req(pctx, "test.text.count@1.0.0", **kw))
        assert r.status == "refused" and r.error_class is ErrorClass.unresolved_reference
        return r.error_code

    ref = {"text": f"exec:{src.execution_id}.text"}
    assert await refused(input_refs=ref) == "ref_not_found"  # another correlation
    assert await refused(input_refs=ref, corr=corr, user=pctx.other_id) == "ref_not_found"
    assert await refused(input_refs={"text": f"exec:{uuid.uuid4()}"}, corr=corr) == "ref_not_found"
    assert await refused(input_refs={"text": "/etc/passwd"}, corr=corr) == "malformed_ref"
    assert await refused(input_refs={"text": "https://evil.test/x"}, corr=corr) == "malformed_ref"
    assert (
        await refused(input_refs={"text": f"exec:{src.execution_id}.nope"}, corr=corr)
        == "ref_path_not_found"
    )
    failed = await executor.execute(
        pctx.maker, _req(pctx, "test.fail.domain@1.0.0", inputs={"text": "x"}, corr=corr)
    )
    assert (
        await refused(input_refs={"text": f"exec:{failed.execution_id}"}, corr=corr)
        == "ref_not_succeeded"
    )


async def test_secrets_never_reach_stored_rows(pctx: Ctx) -> None:
    r = await executor.execute(
        pctx.maker,
        _req(pctx, "test.echo.secret@1.0.0", inputs={"password": kit.SECRET, "note": "hello"}),
    )
    assert r.status == "succeeded"
    async with pctx.maker() as db:
        dump = await db.scalar(
            text("SELECT row_to_json(e)::text FROM plugins.executions e WHERE id = :i"),
            {"i": r.execution_id},
        )
    assert dump and kit.SECRET not in dump
    assert r.output is not None and kit.SECRET not in str(r.output)


async def test_artifact_drafts_become_owned_artifacts(pctx: Ctx) -> None:
    r = await executor.execute(
        pctx.maker,
        _req(pctx, "test.report.markdown@1.0.0", inputs={"title": "Weekly", "body": "all good"}),
    )
    assert r.status == "succeeded" and len(r.artifact_refs) == 1
    art_id = uuid.UUID(r.artifact_refs[0].split(":", 1)[1])
    assert r.output is not None and r.output["artifact"]["artifact_ref"] == r.artifact_refs[0]
    assert "content" not in r.output["artifact"]  # stored once, in the artifact
    async with pctx.maker() as db:
        art = await db.get(Artifact, art_id)
        ver = await db.scalar(select(ArtifactVersion).where(ArtifactVersion.artifact_id == art_id))
    assert art is not None and art.user_id == pctx.user_id and art.kind == "markdown"
    assert ver is not None and "all good" in ver.content


async def test_library_shaped_drafts_are_checked_and_persisted(pctx: Ctx) -> None:
    ok = await executor.execute(
        pctx.maker,
        _req(pctx, "test.report.libdraft@1.0.0", inputs={"title": "Doc", "body": "text"}),
    )
    assert ok.status == "succeeded" and ok.output is not None
    assert ok.output["artifact"]["mime"] == "text/markdown" and len(ok.artifact_refs) == 1
    lie = await executor.execute(
        pctx.maker,
        _req(pctx, "test.report.libdraft@1.0.0", inputs={"title": "lie", "body": "text"}),
    )
    assert (lie.status, lie.error_code, lie.artifact_refs) == ("failed", "bad_artifact_draft", [])


async def test_ineligible_versions_are_refused(pctx: Ctx) -> None:
    for ref, code in (
        ("test.generated.summarise@0.1.0", "lifecycle_draft"),
        ("test.write.gated@1.0.0", "approval_required"),
        ("test.scoped.read@1.0.0", "permission_denied"),
    ):
        r = await executor.execute(pctx.maker, _req(pctx, ref, inputs={"text": "x"}))
        assert (r.status, r.error_code) == ("refused", code), ref
    unknown = await executor.execute(pctx.maker, _req(pctx, "test.nope.none@1.0.0"))
    assert unknown.error_code == "unknown_plugin_version"


async def test_code_changed_without_a_version_bump_is_refused(pctx: Ctx) -> None:
    from dataclasses import replace

    tampered = replace(kit.UPPER, handler=kit.upper_v2)
    catalogue.install(catalogue.Catalogue([tampered] + [s for s in kit.ALL if s is not kit.UPPER]))
    r = await executor.execute(
        pctx.maker, _req(pctx, "test.text.upper@1.0.0", inputs={"text": "a"})
    )
    assert (r.status, r.error_code) == ("refused", "checksum_mismatch")


async def test_ai_calls_under_an_execution_are_counted(pctx: Ctx) -> None:
    """A handler that (through the trace context) causes an ai.usage row is not python-only."""
    eid = uuid.uuid4()

    async def fake_ai_call() -> None:
        ctx = trace.current()
        async with pctx.maker() as db:
            db.add(
                Usage(agent="test", budget="chat", model="m", outcome="ok",
                      execution_id=ctx.execution_id if ctx else None)
            )  # fmt: skip
            await db.commit()

    # Simulate the attribution store writing a row for this execution id mid-run.
    with trace.bind(trace.TraceContext(correlation_id=uuid.uuid4(), execution_id=eid)):
        await fake_ai_call()
    r = await executor.execute(
        pctx.maker,
        _req(pctx, "test.text.count@1.0.0", inputs={"text": "a"}).model_copy(
            update={"execution_id": eid}
        ),
    )
    assert r.status == "succeeded" and not r.python_only and len(r.ai_usage_ids) == 1
    row = await _row(pctx, eid)
    assert row.ai_calls == 1 and row.python_only is False


async def test_stale_running_attempt_is_closed_on_replay(pctx: Ctx) -> None:
    req = _req(pctx, "test.text.count@1.0.0", inputs={"text": "a"}, key="stale-key")
    first = await executor.execute(pctx.maker, req)
    async with pctx.maker() as db:  # pretend the process died mid-run an hour ago
        await db.execute(
            update(PluginExecution)
            .where(PluginExecution.id == first.execution_id)
            .values(status="running", finished_at=None,
                    started_at=datetime.now(UTC) - timedelta(hours=1))
        )  # fmt: skip
        await db.commit()
    again = await executor.execute(pctx.maker, req)
    assert again.replayed and again.status == "timed_out" and again.error_code == "worker_lost"


async def test_retention_purges_only_old_finished_executions(pctx: Ctx) -> None:
    old = await executor.execute(
        pctx.maker, _req(pctx, "test.text.count@1.0.0", inputs={"text": "a"})
    )
    new = await executor.execute(
        pctx.maker, _req(pctx, "test.text.count@1.0.0", inputs={"text": "b"})
    )
    async with pctx.maker() as db:
        await db.execute(
            update(PluginExecution)
            .where(PluginExecution.id == old.execution_id)
            .values(finished_at=datetime.now(UTC) - timedelta(days=400))
        )
        n = await executor.purge_old_executions(db, retention_days=180)
        await db.commit()
        left = set(await db.scalars(select(PluginExecution.id)))
    assert n == 1 and old.execution_id not in left and new.execution_id in left
