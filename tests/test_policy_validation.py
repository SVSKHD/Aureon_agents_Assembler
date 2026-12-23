"""The validation pipeline and bundles (app/plugins/validation.py). Pure: no database; the
sandbox is a fake SandboxRunner (FakeRunner, reused by tests/test_lifecycle_api_db.py), so
no code from a bundle is ever executed here."""

from __future__ import annotations

import asyncio
import io
import zipfile
from types import SimpleNamespace
from typing import Any

import pytest

from app.plugins import validation as v
from app.runtime.policy import DefaultPolicySettings, Isolation
from app.sandbox.protocol import SandboxJob, SandboxResult

PLUGIN_SRC = '''"""Word count (imported)."""


def run(input, config):
    words = input["text"].split()
    return {"words": len(words)}
'''
OBJ = {"type": "object", "additionalProperties": False}


def manifest(**kw: Any) -> dict[str, Any]:
    m: dict[str, Any] = {
        "plugin_id": "imported.text.wordcount",
        "version": "1.0.0",
        "name": "Word count",
        "description": "Counts words.",
        "category": "text",
        "capabilities": ["text"],
        "entrypoint": "plugin:run",
        "input_schema": {**OBJ, "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "output_schema": {**OBJ, "properties": {"words": {"type": "integer"}}},
        "trust": "untrusted",
        "tests": [
            {"name": "two_words", "input": {"text": "a b"}, "expect": {"words": 2}},
            {"name": "bad_input", "input": {}, "expect_error": "plugin_error"},
        ],
    }
    m.update(kw)
    return m


def bundle(files: dict[str, str] | None = None, **kw: Any) -> v.Bundle:
    return v.build_bundle(manifest(**kw), files or {"plugin.py": PLUGIN_SRC}, "")


def row_for(b: v.Bundle, **kw: Any) -> SimpleNamespace:
    vals = v.version_values_from_manifest(b, sandbox_image="aureon-sandbox@sha256:" + "1" * 64)
    vals.update(closure_checksum=None, lifecycle="draft", approval_request_id=None, **kw)
    return SimpleNamespace(**vals)


class FakeRunner:
    """A SandboxRunner double: answers each declared test from a table (never runs code)."""

    def __init__(
        self,
        isolation: Isolation | None = Isolation.runsc,
        answers: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.isolation = isolation
        self.answers = answers if answers is not None else {
            "two_words": {"status": "succeeded", "output": {"words": 2}},
            "bad_input": {"status": "failed", "error_code": "plugin_error"},
        }  # fmt: skip
        self.jobs: list[SandboxJob] = []

    async def available_isolation(self) -> Isolation | None:
        return self.isolation

    async def run(
        self, job: SandboxJob, *, cancelled: asyncio.Event | None = None
    ) -> SandboxResult:
        self.jobs.append(job)
        ans = self.answers[job.labels["test"]]
        return SandboxResult(
            isolation=self.isolation, wall_ms=12, cpu_ms=7, peak_memory_bytes=1 << 20,
            resource_source="cgroup", **ans,
        )  # fmt: skip


async def evidence(b: v.Bundle, runner: Any, **row_kw: Any) -> dict[str, Any]:
    row = row_for(b, **row_kw)
    ctx = v.ValidationContext(runner=runner, allowlist={}, settings=DefaultPolicySettings())
    return await v.validate_sandbox_version(row, b.to_bytes(), ctx)


def statuses(ev: dict[str, Any]) -> dict[str, str]:
    return {c["name"]: c["status"] for c in ev["checks"]}


# --- bundles ----------------------------------------------------------------------------------


def test_bundle_is_a_deterministic_zip_covering_everything() -> None:
    b = bundle()
    data = b.to_bytes()
    assert data == bundle().to_bytes() and v.sha256_hex(data) == b.sha256
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        assert names == sorted(names) == ["aureon_bundle.json", "plugin.py"]
        assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in z.infolist())
    again = v.parse_bundle(data)
    assert again.manifest == b.manifest and dict(again.files) == dict(b.files)
    # the manifest, every file and the lockfile are in the hash
    assert bundle(description="Counts words!").sha256 != b.sha256
    assert bundle({"plugin.py": PLUGIN_SRC + "\n"}).sha256 != b.sha256
    lock = "x==1.0 --hash=sha256:" + "a" * 64
    with_lock = v.build_bundle(manifest(), {"plugin.py": PLUGIN_SRC}, lock)
    assert with_lock.sha256 != b.sha256 and with_lock.lockfile_sha256
    assert v.parse_bundle(with_lock.to_bytes()).lockfile == lock


def test_version_values_point_the_executor_at_the_bundle() -> None:
    b = bundle()
    vals = v.version_values_from_manifest(b, sandbox_image="img@sha256:" + "2" * 64)
    assert vals["source_ref"] == "plugin:run"  # the sandbox executor's entrypoint
    assert vals["artifact_sha256"] == b.sha256 and vals["execution_mode"] == "sandbox"
    assert vals["sandbox_image"].startswith("img@") and vals["trust"] == "untrusted"
    assert b.stored_manifest()["entrypoint"] == "plugin:run"


@pytest.mark.parametrize(
    ("files", "code"),
    [
        ({"../x.py": "x"}, "bad_file_path"),
        ({"/abs.py": "x"}, "bad_file_path"),
        ({"plugin.py": PLUGIN_SRC, "lib.so": "x"}, "bad_file_type"),
        ({"plugin.py": PLUGIN_SRC, "aureon_bundle.json": "{}"}, "bad_file_path"),
        ({"plugin.py": "a\x00b"}, "bad_file_content"),
        ({"plugin.py": "x" * (v.MAX_FILE_BYTES + 1)}, "bundle_too_large"),
        ({f"m{i}.py": "x" for i in range(v.MAX_FILES + 1)}, "bundle_too_large"),
        ({"other.py": PLUGIN_SRC}, "entrypoint_missing"),
    ],
)
def test_bundle_limits(files: dict[str, str], code: str) -> None:
    with pytest.raises(v.BundleError) as e:
        v.build_bundle(manifest(), files, "")
    assert e.value.code == code


def test_parse_bundle_rejects_non_canonical_and_garbage() -> None:
    with pytest.raises(v.BundleError):
        v.parse_bundle(b"not a zip")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("plugin.py", PLUGIN_SRC)
        z.writestr("aureon_bundle.json", '{"format": "aureon.bundle.v1", "manifest": {}}')
    with pytest.raises(v.BundleError):
        v.parse_bundle(buf.getvalue())
    # a re-packed (compressed) copy of a valid bundle is not canonical: refused
    good = bundle()
    buf2 = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(good.to_bytes())) as src,
        zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as dst,
    ):
        for i in src.infolist():
            dst.writestr(i.filename, src.read(i))
    with pytest.raises(v.BundleError) as e:
        v.parse_bundle(buf2.getvalue())
    assert e.value.code == "bad_bundle"


def test_manifest_contract_rules() -> None:
    assert bundle().manifest.problems() == []
    bad = v.Manifest.model_validate(
        manifest(
            side_effect="external_write",
            ai_usage="optional",
            determinism="deterministic",
            retry_eligible=True,
            idempotent=False,
            filesystem="read_data_root",
            input_schema={"type": "object"},
        )
    )
    p = " ".join(bad.problems())
    for words in ("require approval", "idempotent", "cannot use AI", "cannot call models",
                  "data-root", "closed objects"):  # fmt: skip
        assert words in p
    assert "reserved" in " ".join(
        v.Manifest.model_validate(manifest(side_effect="stop")).problems()
    )
    with pytest.raises(Exception):
        v.Manifest.model_validate(manifest(entrypoint="os:system; rm"))
    with pytest.raises(Exception):
        v.Manifest.model_validate(manifest(unknown_field=1))


# --- the static security scan -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("src", "rule"),
    [
        ("import subprocess", "import:subprocess"),
        ("import os\nos.system('x')", "attr:system"),
        ("from os import environ", "name:environ"),
        ("import ctypes", "import:ctypes"),
        ("import socket", "network_import:socket"),
        ("import urllib.request", "network_import:urllib"),
        ("eval('1')", "call:eval"),
        ("exec('1')", "call:exec"),
        ("__import__('os')", "call:__import__"),
        ("getattr(x, 'y')", "call:getattr"),
        ("open('/etc/shadow')", "open_outside_scratch"),
        ("x.__class__.__subclasses__()", "dunder:__class__"),
        ("print(__builtins__)", "dunder:__builtins__"),
        ("import pickle", "import:pickle"),
        ("import MetaTrader5", "import:MetaTrader5"),
        ("mt5.order_send(r)", "attr:order_send"),
        ("def f(:", "syntax_error"),
    ],
)
def test_security_scan_flags(src: str, rule: str) -> None:
    r = v.scan_source("p.py", src, network=False, scratch=False, local_modules=frozenset())
    assert rule in [f["rule"] for f in r.findings], r.findings


def test_security_scan_allows_plain_code_and_scratch() -> None:
    r = v.scan_source("p.py", PLUGIN_SRC, network=False, scratch=False, local_modules=frozenset())
    assert r.ok
    ok = v.scan_source(
        "p.py", "import json, re, math\nopen('/tmp/out.txt', 'w')", network=False, scratch=True,
        local_modules=frozenset(),
    )  # fmt: skip
    assert ok.ok
    local = v.scan_source(
        "p.py", "import helpers\nfrom helpers import x", network=False, scratch=False,
        local_modules=frozenset({"helpers"}),
    )  # fmt: skip
    assert local.ok


# --- the pipeline -----------------------------------------------------------------------------


async def test_pipeline_passes_with_sandboxed_tests() -> None:
    runner = FakeRunner()
    ev = await evidence(bundle(), runner)
    assert ev["passed"] is True, ev
    assert statuses(ev) == {n: "passed" for n in v.CHECKS}
    assert ev["digest"] == v.evidence_digest(ev) and len(ev["digest"]) == 64
    # every declared test ran in the sandbox at the trust level's isolation (untrusted: runsc)
    assert [j.labels["test"] for j in runner.jobs] == ["two_words", "bad_input"]
    assert {j.isolation_required for j in runner.jobs} == {Isolation.runsc}
    assert all(j.artifact_sha256 == bundle().sha256 for j in runner.jobs)
    tests = next(c for c in ev["checks"] if c["name"] == "tests")
    assert tests["cases"][0]["cpu_ms"] == 7  # measured values recorded, never invented
    assert v.evidence_problems(row_for(bundle()), ev) == []


async def test_no_runner_or_weak_isolation_fails_closed() -> None:
    ev = await evidence(bundle(), None)
    assert ev["passed"] is False and statuses(ev)["tests"] == "failed"
    weak = await evidence(bundle(), FakeRunner(isolation=Isolation.runc_hardened))
    assert statuses(weak)["tests"] == "failed"
    reviewed = await evidence(bundle(trust="reviewed"), FakeRunner(Isolation.runc_hardened))
    assert reviewed["passed"] is True  # reviewed code needs only the hardened runtime


async def test_failing_cases_fail_the_tests_check() -> None:
    wrong = FakeRunner(answers={
        "two_words": {"status": "succeeded", "output": {"words": 3}},
        "bad_input": {"status": "succeeded", "output": {"words": 0}},
    })  # fmt: skip
    ev = await evidence(bundle(), wrong)
    case = {c["name"]: c for c in next(c for c in ev["checks"] if c["name"] == "tests")["cases"]}
    assert case["two_words"]["status"] == "failed" and case["bad_input"]["status"] == "failed"
    no_tests = await evidence(bundle(tests=[]), FakeRunner())
    assert statuses(no_tests)["tests"] == "failed"


async def test_security_findings_fail_validation() -> None:
    evil = bundle({"plugin.py": PLUGIN_SRC + "\nimport subprocess\n"})
    ev = await evidence(evil, FakeRunner())
    assert statuses(ev)["security"] == "failed" and ev["passed"] is False


async def test_dependencies_must_be_pinned_and_installed() -> None:
    lock = "left-pad==1.0.0 --hash=sha256:" + "a" * 64
    b = v.build_bundle(manifest(dependencies=[("left-pad", "==1.0.0")]), {"plugin.py": PLUGIN_SRC},
                       lock)  # fmt: skip
    row = row_for(b)
    ctx = v.ValidationContext(runner=FakeRunner(), allowlist={}, settings=DefaultPolicySettings())
    ev = await v.validate_sandbox_version(row, b.to_bytes(), ctx)
    assert statuses(ev)["dependencies"] == "failed"  # not in the sandbox image
    ctx2 = v.ValidationContext(
        runner=FakeRunner(), allowlist={"left-pad": "1.0.0"}, settings=DefaultPolicySettings()
    )
    assert (await v.validate_sandbox_version(row, b.to_bytes(), ctx2))["passed"] is True
    unpinned = v.build_bundle(manifest(), {"plugin.py": PLUGIN_SRC}, "left-pad>=1")
    assert statuses(await evidence(unpinned, FakeRunner()))["dependencies"] == "failed"


async def test_integrity_and_drift() -> None:
    b = bundle()
    row = row_for(b)
    ctx = v.ValidationContext(runner=FakeRunner(), allowlist={}, settings=DefaultPolicySettings())
    tampered = await v.validate_sandbox_version(row, bundle(description="x").to_bytes(), ctx)
    assert statuses(tampered)["integrity"] == "failed"
    missing = await v.validate_sandbox_version(row, None, ctx)
    assert set(statuses(missing).values()) == {"failed"}
    # evidence is bound to the version, the artifact and its own content
    ev = await evidence(b, FakeRunner())
    assert v.evidence_problems(row_for(bundle(description="other")), ev)
    assert v.evidence_problems(row, ev) == []
    failed = await evidence(b, None)
    forged = {**failed, "passed": True,
              "checks": [{**c, "status": "passed"} for c in failed["checks"]]}  # fmt: skip
    assert "evidence digest does not match its content" in v.evidence_problems(row, forged)
    assert v.evidence_problems(row, {}) == ["no validation evidence"]


async def test_row_and_manifest_must_agree() -> None:
    b = bundle()
    ev = await evidence(b, FakeRunner(), side_effect="external_write")
    assert statuses(ev)["schema"] == "failed"


def test_decode_files() -> None:
    assert v.decode_files({"a.py": "eA=="}, "base64") == {"a.py": "x"}
    with pytest.raises(v.BundleError):
        v.decode_files({"a.py": "!!"}, "base64")
