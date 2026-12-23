"""Plugin lifecycle through the HTTP API and the existing ApprovalGate (Phase 3 D+E):
import -> validate -> request-approval -> approve (quorum, re-auth) -> activate -> disable
-> revoke; refusals without approval, drift invalidation, immutability, idempotency, audit
and 403 for non-admins. The sandbox is tests/test_policy_validation.FakeRunner: no bundle
code is ever executed."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.auth.security import hash_password
from app.models.auth import ROLE_ADMIN, AuditEvent, Role, User
from app.plugins import registry
from app.plugins.contract import PermissionContext
from app.runtime.policy import DefaultPolicySettings, Isolation, resolve_policy
from tests.test_approval_engine_db import PASSWORD, add_policy, approve, env  # noqa: F401
from tests.test_policy_validation import PLUGIN_SRC, FakeRunner, manifest

pytestmark = pytest.mark.db

PID, VER = "imported.text.wordcount", "1.0.0"
BASE = f"/api/v1/plugins/{PID}/versions/{VER}"


def post(e: Any, who: str, url: str, key: str | None, body: Any = None) -> Any:
    headers = {"x-csrf-token": e.csrf[who]}
    if key is not None:
        headers["Idempotency-Key"] = key
    return e.clients[who].post(url, json=body if body is not None else {}, headers=headers)


async def add_admin(e: Any, who: str) -> None:
    """A further admin (the env has two; a quorum of two others needs a third)."""
    async with e.maker() as db, db.begin():
        role = await db.scalar(select(Role.id).where(Role.name == ROLE_ADMIN))
        u = User(email=f"{who}@spasta.online", password_hash=hash_password(PASSWORD), role_id=role)
        db.add(u)
        await db.flush()
        e.ids[who] = u.id
    c = AsyncClient(transport=e.clients["admin"]._transport, base_url="https://test")
    r = await c.post(
        "/api/auth/login", json={"email": f"{who}@spasta.online", "password": PASSWORD}
    )
    e.clients[who], e.csrf[who] = c, r.json()["csrf_token"]


IMPORT = {"manifest": manifest(), "files": {"plugin.py": PLUGIN_SRC}}


async def _lifecycle(e: Any) -> str:
    rows = await e.sql(
        "SELECT lifecycle FROM plugins.plugin_versions WHERE plugin_id=:p AND version=:v",
        p=PID, v=VER,
    )  # fmt: skip
    return str(rows[0][0])


async def _audit(e: Any) -> list[str]:
    async with e.maker() as db:
        return list(
            await db.scalars(
                select(AuditEvent.event_type)
                .where(AuditEvent.details["plugin"].astext == f"{PID}@{VER}")
                .order_by(AuditEvent.id)
            )
        )


async def _imported_and_validated(e: Any) -> None:
    e.app.state.sandbox_runner = FakeRunner()
    r = await post(e, "admin", "/api/v1/plugins/imports", "import-0001", IMPORT)
    assert r.status_code == 201, r.text
    r = await post(e, "admin", f"{BASE}/validate", "validate-0001")
    assert r.status_code == 200, r.text
    assert r.json()["lifecycle"] == "validated"


async def test_full_lifecycle_through_the_approval_gate(env: Any) -> None:  # noqa: F811
    async with env() as e:
        runner = FakeRunner()
        e.app.state.sandbox_runner = runner

        # --- import: a draft, never executed ---------------------------------------------
        r = await post(e, "admin", "/api/v1/plugins/imports", "import-0001", IMPORT)
        assert r.status_code == 201, r.text
        imp = r.json()
        assert imp["operation"] == "import" and imp["created"] is True
        assert imp["lifecycle"] == "draft" and len(imp["artifact_sha256"]) == 64
        rows = await e.sql(
            "SELECT execution_mode, trust, creation_method, source_ref, artifact_sha256 "
            "FROM plugins.plugin_versions WHERE plugin_id=:p", p=PID,
        )  # fmt: skip
        assert rows[0][:4] == ("sandbox", "untrusted", "imported", "plugin:run")
        art = await e.sql(
            "SELECT size_bytes, manifest->>'entrypoint' FROM plugins.artifacts WHERE sha256=:s",
            s=imp["artifact_sha256"],
        )
        assert art[0][1] == "plugin:run"
        assert runner.jobs == []  # importing runs nothing

        # --- nothing executes or activates before validation + approval -------------------
        r = await post(e, "admin", f"{BASE}/activate", "act-early-01", {"reason": "too soon"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "illegal_lifecycle_move"
        r = await post(e, "admin", f"{BASE}/request-approval", "req-early-01")
        assert r.status_code == 409 and r.json()["detail"]["code"] == "not_validated"

        # --- validate: the declared tests run in the (fake) sandbox -----------------------
        r = await post(e, "admin", f"{BASE}/validate", "validate-0001")
        assert r.status_code == 200, r.text
        val = r.json()
        assert val["lifecycle"] == "validated" and val["validation"]["passed"] is True
        assert [c["name"] for c in val["validation"]["checks"]] == [
            "schema", "dependencies", "security", "integrity", "tests",
        ]  # fmt: skip
        assert len(runner.jobs) == 2 and runner.jobs[0].isolation_required is Isolation.runsc

        # --- quorum of two admins, through the existing ApprovalGate ----------------------
        await add_policy(e, "plugin.version", required_approvals=2)
        try:
            r = await post(e, "admin", f"{BASE}/request-approval", "req-approval-01")
            assert r.status_code == 200, r.text
            aid = uuid.UUID(r.json()["approval_id"])
            assert r.json()["lifecycle"] == "pending_approval"
            d = (await e.get("admin", f"/api/v1/approvals/{aid}")).json()
            assert d["kind"] == "plugin.version" and d["target"] == f"{PID}@{VER}"
            assert {a["name"] for a in d["artifacts"]} == {"version", "evidence", "artifact"}

            # the requester cannot approve their own request while other admins exist
            r = await approve(e, "admin", aid)
            assert r.status_code == 403 and r.json()["detail"]["code"] == (
                "self_approval_not_allowed"
            )
            # a non-admin cannot approve at all
            assert (await approve(e, "a", aid)).status_code == 403
            await add_admin(e, "admin3")
            r = await approve(e, "admin3", aid)
            assert r.status_code == 200 and r.json()["status"] == "pending"
            r = await post(e, "admin", f"{BASE}/activate", "act-half-001", {"reason": "half"})
            assert r.status_code == 409  # one approval of two: still pending
            assert await _lifecycle(e) == "pending_approval"

            r = await approve(e, "admin2", aid)
            assert r.status_code == 200 and r.json()["status"] == "executed", r.text
            assert await _lifecycle(e) == "approved"
        finally:
            await e.sql("DELETE FROM audit.approval_policies WHERE kind_pattern='plugin.version'")

        # --- activate: evidence + executed approval + artifact re-hash --------------------
        r = await post(e, "admin", f"{BASE}/activate", "activate-001", {"reason": "go live"})
        assert r.status_code == 200, r.text
        assert r.json()["lifecycle"] == "active"
        async with e.maker() as db:
            row = await registry.get_version(db, PID, VER)
            assert row is not None and await registry.activation_problems(db, row) == []
            # the policy now admits it in the sandbox (and only there)
            perm = PermissionContext(user_id=e.ids["admin"], scopes=frozenset())
            d1 = resolve_policy(
                row, perm, settings=DefaultPolicySettings(SANDBOX_ENABLED=True),
                available_isolation=Isolation.runsc, integrity_ok=True,
            )  # fmt: skip
            assert d1.allowed, d1.refusals
            assert registry.check_eligible(row, perm)  # never in-process

        # --- published versions are immutable ---------------------------------------------
        for stmt in (
            "UPDATE plugins.plugin_versions SET artifact_sha256 = repeat('0', 64) "
            "WHERE plugin_id = :p",
            "UPDATE plugins.plugin_versions SET source_ref = 'plugin:other' WHERE plugin_id = :p",
            "DELETE FROM plugins.plugin_versions WHERE plugin_id = :p",
        ):
            with pytest.raises(DBAPIError):
                await e.sql(stmt, p=PID)
        with pytest.raises(DBAPIError):
            await e.sql(
                "UPDATE plugins.artifacts SET content = 'x' WHERE sha256 = :s",
                s=imp["artifact_sha256"],
            )
        same = await post(e, "admin", "/api/v1/plugins/imports", "import-0002", IMPORT)
        assert same.status_code == 201 and same.json()["created"] is False
        other = {**IMPORT, "files": {"plugin.py": PLUGIN_SRC + "\n# changed\n"}}
        r = await post(e, "admin", "/api/v1/plugins/imports", "import-0003", other)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "version_conflict"

        # --- disable / re-activate / revoke -----------------------------------------------
        r = await post(e, "admin", f"{BASE}/disable", "disable-001", {"reason": "pause"})
        assert r.status_code == 200 and r.json()["lifecycle"] == "disabled"
        r = await post(e, "admin", f"{BASE}/activate", "activate-002", {"reason": "resume"})
        assert r.status_code == 200 and r.json()["lifecycle"] == "active"
        body = {"reason": "found a data leak", "category": "security"}
        r = await post(e, "admin", f"{BASE}/revoke", "revoke-0001", body)
        assert r.status_code == 200, r.text
        assert r.json()["lifecycle"] == "revoked" and r.json()["running_executions"] == 0
        async with e.maker() as db:
            st = (await registry.revocation_status(db, [f"{PID}@{VER}"]))[f"{PID}@{VER}"]
            assert st.revoked and st.category == "security" and st.dependents_refused
            assert st.running_action("runsc") == "cancel_at_heartbeat"
            assert st.running_action("inproc") == "finish_flagged"
            row = await registry.get_version(db, PID, VER)
            assert row is not None
            d2 = resolve_policy(
                row, perm, settings=DefaultPolicySettings(SANDBOX_ENABLED=True),
                available_isolation=Isolation.runsc, integrity_ok=True,
            )  # fmt: skip
            assert d2.refusals[0] == "plugin_revoked"
        r = await post(e, "admin", f"{BASE}/activate", "activate-003", {"reason": "undo"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "revoked_terminal"

        # --- every transition is audited ---------------------------------------------------
        kinds = await _audit(e)
        for k in (
            "plugin_imported", "plugin_lifecycle_draft", "plugin_validation_finished",
            "plugin_lifecycle_validated", "plugin_approval_requested",
            "plugin_lifecycle_pending_approval", "plugin_lifecycle_approved", "plugin_approved",
            "plugin_lifecycle_active", "plugin_lifecycle_disabled", "plugin_lifecycle_revoked",
            "plugin_revoked",
        ):  # fmt: skip
            assert k in kinds, (k, kinds)


async def test_drift_invalidates_and_denial_returns_to_validated(env: Any) -> None:  # noqa: F811
    async with env() as e:
        await _imported_and_validated(e)
        r = await post(e, "admin", f"{BASE}/request-approval", "req-drift-01")
        aid = r.json()["approval_id"]
        # the evidence changes after the request was filed: the approval is for other content
        await e.sql(
            "UPDATE plugins.plugin_versions SET test_evidence = test_evidence || "
            '\'{"note": "edited"}\'::jsonb WHERE plugin_id = :p',
            p=PID,
        )
        r = await approve(e, "admin2", aid)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "approval_invalidated", r.text
        d = (await e.get("admin", f"/api/v1/approvals/{aid}")).json()
        assert d["status"] == "invalidated"
        assert await _lifecycle(e) == "validated"
        # a fresh request can be denied: back to validated, never approved
        r = await post(e, "admin", f"{BASE}/validate", "revalidate-1")
        assert r.json()["validation"]["passed"] is True
        r = await post(e, "admin", f"{BASE}/request-approval", "req-deny-001")
        aid2 = r.json()["approval_id"]
        r = await e.send(
            "admin", "POST", f"/api/v1/approvals/{aid2}/deny", json={"reason": "not needed"}
        )
        assert r.status_code == 200 and r.json()["status"] == "denied", r.text
        assert await _lifecycle(e) == "validated"
        # the generic lifecycle endpoint cannot approve or activate either
        for to in ("approved", "active"):
            r = await e.send(
                "admin", "POST", f"{BASE}/lifecycle", json={"to": to, "reason": "shortcut"}
            )
            assert r.status_code == 409, (to, r.text)


async def test_failed_validation_stays_draft(env: Any) -> None:  # noqa: F811
    async with env() as e:
        e.app.state.sandbox_runner = FakeRunner(
            answers={
                "two_words": {"status": "succeeded", "output": {"words": 5}},
                "bad_input": {"status": "failed", "error_code": "plugin_error"},
            }
        )
        await post(e, "admin", "/api/v1/plugins/imports", "import-fail-1", IMPORT)
        r = await post(e, "admin", f"{BASE}/validate", "validate-fail-1")
        assert r.status_code == 200 and r.json()["validation"]["passed"] is False
        assert r.json()["lifecycle"] == "draft"
        # no sandbox at all: fails closed, never runs in-process
        e.app.state.sandbox_runner = None
        r = await post(e, "admin", f"{BASE}/validate", "validate-fail-2")
        assert r.json()["validation"]["passed"] is False
        checks = {c["name"]: c["status"] for c in r.json()["validation"]["checks"]}
        assert checks["tests"] == "failed" and checks["security"] == "passed"


async def test_authorization_csrf_and_idempotency(env: Any) -> None:  # noqa: F811
    async with env() as e:
        e.app.state.sandbox_runner = FakeRunner()
        url = "/api/v1/plugins/imports"
        assert (await post(e, "a", url, "import-user-1", IMPORT)).status_code == 403
        no_csrf = await e.clients["admin"].post(
            url, json=IMPORT, headers={"Idempotency-Key": "import-nocsrf"}
        )
        assert no_csrf.status_code == 403
        assert (await post(e, "admin", url, None, IMPORT)).status_code == 422  # key required
        for path in ("validate", "request-approval", "activate", "disable", "revoke"):
            body = {"reason": "attempt", "category": "other"} if path == "revoke" else (
                {"reason": "attempt"} if path in ("activate", "disable") else {}
            )  # fmt: skip
            r = await post(e, "a", f"{BASE}/{path}", f"user-{path}", body)
            assert r.status_code == 403, path

        first = await post(e, "admin", url, "import-idem-1", IMPORT)
        again = await post(e, "admin", url, "import-idem-1", IMPORT)
        assert first.status_code == 201 and again.status_code == 201
        assert again.json()["replayed"] is True
        assert {k: v for k, v in again.json().items() if k != "replayed"} == {
            k: v for k, v in first.json().items() if k != "replayed"
        }
        other = {**IMPORT, "manifest": manifest(version="1.0.1")}
        clash = await post(e, "admin", url, "import-idem-1", other)
        assert clash.status_code == 409 and clash.json()["detail"]["code"] == (
            "idempotency_conflict"
        )
        # a replayed revoke does not revoke twice (and keys are per admin)
        await post(e, "admin", f"{BASE}/validate", "validate-idem")
        body = {"reason": "superseded by 1.0.1", "category": "superseded"}
        r1 = await post(e, "admin", f"{BASE}/revoke", "revoke-idem-1", body)
        r2 = await post(e, "admin", f"{BASE}/revoke", "revoke-idem-1", body)
        assert r1.status_code == r2.status_code == 200 and r2.json()["replayed"] is True
        assert (await _audit(e)).count("plugin_revoked") == 1
        r3 = await post(e, "admin2", f"{BASE}/revoke", "revoke-idem-1", body)
        assert r3.status_code == 409 and r3.json()["detail"]["code"] == "revoked_terminal"
        bad = await post(e, "admin", "/api/v1/plugins/imports", "import-bad-1",
                         {**IMPORT, "files": {"../evil.py": "x"}})  # fmt: skip
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "bad_file_path"
        rows = await e.sql(
            "SELECT operation FROM plugins.lifecycle_requests WHERE actor_user_id = :u "
            "ORDER BY id", u=e.ids["admin"],
        )  # fmt: skip
        assert [r[0] for r in rows] == ["import", "validate", "revoke"]


async def test_builtin_ids_cannot_be_imported(env: Any) -> None:  # noqa: F811
    async with env() as e:
        m = manifest(plugin_id="text.regex.match", version="9.0.0")
        r = await post(e, "admin", "/api/v1/plugins/imports", "import-builtin",
                       {"manifest": m, "files": {"plugin.py": PLUGIN_SRC}})  # fmt: skip
        assert r.status_code == 422 and r.json()["detail"]["code"] == "builtin_plugin_id"
        assert not await e.sql(
            "SELECT 1 FROM plugins.plugin_versions WHERE plugin_id='text.regex.match' "
            "AND version='9.0.0'"
        )


async def test_pinned_checksums_for_the_workflow_compiler(env: Any) -> None:  # noqa: F811
    from app.plugins.closure import pinned_checksums

    async with env() as e:  # the app's startup sync registered the built-in catalogue
        await post(e, "admin", "/api/v1/plugins/imports", "import-pin-01", IMPORT)
        refs = ["text.regex.match@1.1.0", f"{PID}@{VER}", "nope.missing@1.0.0"]
        async with e.maker() as db:
            got = await pinned_checksums(db, refs)
        builtin = got["text.regex.match@1.1.0"]
        assert builtin.verified and builtin.closure_checksum and builtin.artifact_sha256 is None
        imported = got[f"{PID}@{VER}"]
        assert imported.verified and imported.artifact_sha256 and imported.problem is None
        assert got["nope.missing@1.0.0"].problem == "not_registered"
        assert set(builtin.as_dict()) == {
            "checksum", "closure_checksum", "artifact_sha256", "lockfile_sha256", "verified",
        }  # fmt: skip
