"""Small test plugins and DB helpers shared by the tests/test_plugins_*_db.py modules.

These specs exist only in tests: the built-in capability library is a separate workstream
(app/plugins/library). No test functions live here.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.auth import User
from app.plugins import catalogue
from app.plugins.contract import (
    Category,
    CreationMethod,
    Determinism,
    ExecutionMode,
    NoConfig,
    PluginContext,
    PluginError,
    PluginSpec,
    Provenance,
    ResourceLimits,
    Security,
    SideEffect,
    Strict,
)

PASSWORD = "correct horse battery staple"
SECRET = "sk-test-0123456789abcdefABCDEF"  # must never appear in stored traces


# --- models -----------------------------------------------------------------------------------


class TextIn(Strict):
    text: str


class UpperOut(Strict):
    text: str
    length: int


class CountOut(Strict):
    words: int


class ValuesIn(Strict):
    values: list[float]


class TotalOut(Strict):
    total: float


class SleepIn(Strict):
    seconds: float


class EmptyOut(Strict):
    ok: bool = True


class SecretIn(Strict):
    password: str
    note: str


class SecretOut(Strict):
    note: str
    api_token: str


class ReportIn(Strict):
    title: str
    body: str


class ArtifactDraftOut(Strict):
    kind: str
    title: str
    content: str


class ReportOut(Strict):
    artifact: ArtifactDraftOut
    lines: int


class LibDraft(Strict):  # the library's report.artifact.draft shape
    kind: str
    title: str
    content: str
    mime: str
    size_bytes: int
    sha256: str


class LibDraftOut(Strict):
    artifact: LibDraft


class BigOut(Strict):
    blob: str


class PrefixConfig(Strict):
    prefix: str = ""


# --- handlers (module level: the checksum reads their source) ---------------------------------


def upper(ctx: PluginContext, inp: TextIn, cfg: PrefixConfig) -> UpperOut:
    out = cfg.prefix + inp.text.upper()
    return UpperOut(text=out, length=len(out))


def upper_v2(ctx: PluginContext, inp: TextIn, cfg: PrefixConfig) -> UpperOut:
    out = (cfg.prefix + inp.text).upper()  # behaviour changed: a new version
    return UpperOut(text=out, length=len(out))


def count_words(ctx: PluginContext, inp: TextIn, cfg: NoConfig) -> CountOut:
    return CountOut(words=len(inp.text.split()))


def total(ctx: PluginContext, inp: ValuesIn, cfg: NoConfig) -> TotalOut:
    return TotalOut(total=float(sum(inp.values)))


def sleep(ctx: PluginContext, inp: SleepIn, cfg: NoConfig) -> EmptyOut:
    time.sleep(inp.seconds)
    return EmptyOut()


def domain_error(ctx: PluginContext, inp: TextIn, cfg: NoConfig) -> EmptyOut:
    raise PluginError("empty_text", "text was empty")


def crash(ctx: PluginContext, inp: TextIn, cfg: NoConfig) -> EmptyOut:
    raise RuntimeError(f"connection to db failed with password {inp.text}")


def bad_output(ctx: PluginContext, inp: TextIn, cfg: NoConfig) -> EmptyOut:
    return {"unexpected": inp.text}  # type: ignore[return-value]


def big_output(ctx: PluginContext, inp: TextIn, cfg: NoConfig) -> BigOut:
    return BigOut(blob=inp.text * 5000)


def echo_secret(ctx: PluginContext, inp: SecretIn, cfg: NoConfig) -> SecretOut:
    ctx.record_side_effect("noted", authorization=f"Bearer {inp.password}")
    return SecretOut(note=f"{inp.note} with key {inp.password}", api_token=inp.password)


def report(ctx: PluginContext, inp: ReportIn, cfg: NoConfig) -> ReportOut:
    content = f"# {inp.title}\n\n{inp.body}\n"
    return ReportOut(
        artifact=ArtifactDraftOut(kind="markdown", title=inp.title, content=content),
        lines=content.count("\n"),
    )


def lib_draft(ctx: PluginContext, inp: ReportIn, cfg: NoConfig) -> LibDraftOut:
    import hashlib

    raw = inp.body.encode()
    size = len(raw) if inp.title != "lie" else len(raw) + 1
    return LibDraftOut(
        artifact=LibDraft(kind="document", title=inp.title, content=inp.body,
                          mime="text/markdown", size_bytes=size,
                          sha256=hashlib.sha256(raw).hexdigest())
    )  # fmt: skip


FLAKY_CALLS: dict[str, int] = {}


def flaky(ctx: PluginContext, inp: TextIn, cfg: NoConfig) -> CountOut:
    n = FLAKY_CALLS.get(inp.text, 0) + 1
    FLAKY_CALLS[inp.text] = n
    if n == 1:
        raise ConnectionError("transient")
    return CountOut(words=n)


# --- specs ------------------------------------------------------------------------------------


def _spec(
    pid: str,
    handler: object,
    inp: type[BaseModel],
    out: type[BaseModel],
    *,
    caps: set[str],
    category: Category = Category.text,
    version: str = "1.0.0",
    **kw: object,
) -> PluginSpec:
    return PluginSpec(
        plugin_id=pid,
        name=pid.replace(".", " ").title(),
        description=f"test plugin {pid}",
        version=version,
        category=category,
        capabilities=frozenset(caps),
        input_model=inp,
        output_model=out,
        handler=handler,  # type: ignore[arg-type]
        provenance=Provenance(
            source_ref=f"tests.test_plugins_kit:{getattr(handler, '__name__', 'none')}",
            test_refs=("tests/test_plugins_executor_db.py",),
        ),
        **kw,  # type: ignore[arg-type]
    )


UPPER = _spec(
    "test.text.upper",
    upper,
    TextIn,
    UpperOut,
    caps={"text.transform.upper"},
    config_model=PrefixConfig,
    replaces_ai_purpose="unstructured_interpretation",
)
UPPER_V2 = replace(UPPER, version="1.1.0", handler=upper_v2)
COUNT = _spec("test.text.count", count_words, TextIn, CountOut, caps={"text.stats"})
SUM = _spec(
    "test.math.sum", total, ValuesIn, TotalOut, caps={"math.sum"}, category=Category.analysis
)
SLEEP = _spec(
    "test.slow.sleep",
    sleep,
    SleepIn,
    EmptyOut,
    caps={"control.sleep"},
    category=Category.control,
    limits=ResourceLimits(timeout_seconds=1),
)
DOMAIN_ERR = _spec("test.fail.domain", domain_error, TextIn, EmptyOut, caps={"test.fail"})
CRASH = _spec("test.fail.crash", crash, TextIn, EmptyOut, caps={"test.fail"})
BAD_OUT = _spec("test.bad.output", bad_output, TextIn, EmptyOut, caps={"test.bad"})
BIG = _spec(
    "test.big.output",
    big_output,
    TextIn,
    BigOut,
    caps={"test.big"},
    limits=ResourceLimits(max_input_bytes=200, max_output_bytes=20_000),
)
SECRETIVE = _spec("test.echo.secret", echo_secret, SecretIn, SecretOut, caps={"test.secret"})
REPORT = _spec(
    "test.report.markdown",
    report,
    ReportIn,
    ReportOut,
    caps={"reporting.markdown"},
    category=Category.reporting,
    side_effect=SideEffect.artifact,
)
LIB_DRAFT = _spec(
    "test.report.libdraft",
    lib_draft,
    ReportIn,
    LibDraftOut,
    caps={"report.artifact.draft"},
    category=Category.reporting,
    side_effect=SideEffect.artifact,
)
FLAKY = _spec("test.flaky.count", flaky, TextIn, CountOut, caps={"test.flaky"})
DRAFT = PluginSpec(
    plugin_id="test.generated.summarise",
    name="Generated summariser",
    description="an AI-generated candidate: describe-only in Phase 2",
    version="0.1.0",
    category=Category.text,
    capabilities=frozenset({"text.summarise"}),
    input_model=TextIn,
    output_model=CountOut,
    handler=None,
    execution_mode=ExecutionMode.sandbox,
    determinism=Determinism.nondeterministic,
    provenance=Provenance(creation_method=CreationMethod.ai_generated, author="claude"),
)
GATED = _spec(
    "test.write.gated",
    count_words,
    TextIn,
    CountOut,
    caps={"test.write"},
    side_effect=SideEffect.internal_write,
    security=Security(approval_required=True),
)
ADMIN_ONLY = _spec(
    "test.scoped.read",
    count_words,
    TextIn,
    CountOut,
    caps={"test.scoped"},
    security=Security(permissions=frozenset({"freefall:read"})),
)

ALL = [UPPER, UPPER_V2, COUNT, SUM, SLEEP, DOMAIN_ERR, CRASH, BAD_OUT, BIG, SECRETIVE, REPORT,
       FLAKY, DRAFT, GATED, ADMIN_ONLY, LIB_DRAFT]  # fmt: skip


# --- DB context -------------------------------------------------------------------------------


@dataclass
class Ctx:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    admin_id: uuid.UUID
    user_id: uuid.UUID
    other_id: uuid.UUID


@pytest.fixture
async def pctx(db_clean: str, settings: Settings) -> AsyncIterator[Ctx]:
    from app.auth.security import hash_password
    from app.plugins import registry

    engine = create_async_engine(db_clean)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        users = [
            User(email=f"{n}@test.local", password_hash=hash_password(PASSWORD), role_id=r)
            for n, r in (("admin", 1), ("user", 2), ("other", 2))
        ]
        db.add_all(users)
        await db.flush()
        ids = [u.id for u in users]
    catalogue.install(catalogue.Catalogue(ALL))
    async with maker() as db:
        await registry.sync_catalogue(db, ALL, actor="test")
        await db.commit()
    tuned = settings.model_copy(
        update={
            "ORCH_TASK_LEASE_SECONDS": 120,
            "ORCH_TASK_WORKER_CONCURRENCY": 4,
            "ORCH_TASK_MAX_RUNNING_PER_USER": 4,
            "ORCH_TASK_MAX_STEPS": 10,
        }
    )
    FLAKY_CALLS.clear()
    try:
        yield Ctx(maker, tuned, ids[0], ids[1], ids[2])
    finally:
        catalogue.install(None)
        await engine.dispose()
