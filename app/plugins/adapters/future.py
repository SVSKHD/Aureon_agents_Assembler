"""Contracts for capabilities that do not exist yet (Phase 3+). Described only: no handler,
`execution_mode=worker`; the registry records them in lifecycle `draft`, which can never execute
(EXECUTABLE_STATES). They pin the input/output/security shape early so workflows and the Phase 3
sandbox/egress work can target a stable contract. NOT part of builtin_plugins()."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.plugins.contract import (
    Category,
    Determinism,
    ExecutionMode,
    NetworkAccess,
    PluginSpec,
    ResourceLimits,
    Security,
    SideEffect,
    Strict,
)
from app.plugins.library.common import make

_NOTE = " Phase 3 contract: registered as draft, not executable, no implementation yet."
_TESTS = ("test_future_contracts",)


class FetchInput(Strict):
    url: str = Field(min_length=8, max_length=2000, pattern=r"^https://")
    method: Literal["GET", "HEAD"] = "GET"
    accept: str | None = Field(default=None, max_length=200)


class FetchOutput(Strict):
    status: int
    final_url: str
    content_type: str | None
    body_base64: str
    truncated: bool


class RenderInput(Strict):
    url: str = Field(min_length=8, max_length=2000, pattern=r"^https://")
    wait_ms: int = Field(default=2000, ge=0, le=30_000)
    screenshot: bool = False


class RenderOutput(Strict):
    final_url: str
    html: str
    screenshot_png_base64: str | None = None


class HtmlInput(Strict):
    html: str = Field(max_length=5_000_000)
    base_url: str | None = Field(default=None, max_length=2000)


class HtmlOutput(Strict):
    title: str | None
    text: str
    links: list[str]
    tables: list[dict[str, Any]]


class MailSearchInput(Strict):
    query: str = Field(min_length=1, max_length=500)
    max_results: int = Field(default=20, ge=1, le=100)


class MailSearchOutput(Strict):
    messages: list[dict[str, Any]]


class MailDraftInput(Strict):
    to: list[str] = Field(min_length=1, max_length=20)
    subject: str = Field(max_length=300)
    body: str = Field(max_length=100_000)
    thread_id: str | None = Field(default=None, max_length=200)


class MailDraftOutput(Strict):
    draft_id: str


def future_contracts() -> list[PluginSpec]:
    net = Security(network=NetworkAccess.allowlist, permissions=frozenset({"net:fetch"}))
    return [
        make(
            plugin_id="net.fetch",
            name="Fetch a URL",
            description="HTTPS GET/HEAD through the egress proxy allow-list, size-capped." + _NOTE,
            category=Category.ingestion,
            capabilities={"net.fetch"},
            input_model=FetchInput,
            output_model=FetchOutput,
            handler=None,
            execution_mode=ExecutionMode.worker,
            determinism=Determinism.nondeterministic,
            security=net,
            tests=_TESTS,
            limits=ResourceLimits(timeout_seconds=60, max_output_bytes=10_000_000),
            tags={"future"},
        ),
        make(
            plugin_id="net.browser.render",
            name="Render a page in a browser",
            description="Headless browser render of an allow-listed HTTPS page." + _NOTE,
            category=Category.ingestion,
            capabilities={"net.browser.render"},
            input_model=RenderInput,
            output_model=RenderOutput,
            handler=None,
            execution_mode=ExecutionMode.worker,
            determinism=Determinism.nondeterministic,
            security=Security(
                network=NetworkAccess.allowlist, permissions=frozenset({"net:browser"})
            ),
            limits=ResourceLimits(
                timeout_seconds=120, max_output_bytes=20_000_000, memory_mb=2048, cpu_seconds=120
            ),
            tests=_TESTS,
            tags={"future"},
        ),
        make(
            plugin_id="html.extract",
            name="Extract text and links from HTML",
            description="Title, visible text, absolute links and tables from HTML content "
            "(no fetching)." + _NOTE,
            category=Category.text,
            capabilities={"html.extract"},
            input_model=HtmlInput,
            output_model=HtmlOutput,
            handler=None,
            execution_mode=ExecutionMode.worker,
            limits=ResourceLimits(timeout_seconds=60, max_input_bytes=6_000_000),
            tests=_TESTS,
            tags={"future"},
        ),
        make(
            plugin_id="gmail.search",
            name="Search Gmail",
            description="Search the connected mailbox (read-only)." + _NOTE,
            category=Category.integration,
            capabilities={"mail.search"},
            input_model=MailSearchInput,
            output_model=MailSearchOutput,
            handler=None,
            execution_mode=ExecutionMode.worker,
            determinism=Determinism.nondeterministic,
            security=Security(
                network=NetworkAccess.allowlist,
                permissions=frozenset({"gmail:read"}),
                secret_refs=frozenset({"GMAIL_OAUTH_TOKEN"}),
            ),
            limits=ResourceLimits(timeout_seconds=60),
            tests=_TESTS,
            tags={"future"},
        ),
        make(
            plugin_id="gmail.draft",
            name="Create a Gmail draft",
            description="Create (never send) a draft in the connected mailbox; needs "
            "approval." + _NOTE,
            category=Category.integration,
            capabilities={"mail.draft"},
            input_model=MailDraftInput,
            output_model=MailDraftOutput,
            handler=None,
            execution_mode=ExecutionMode.worker,
            determinism=Determinism.nondeterministic,
            side_effect=SideEffect.external_write,
            idempotent=False,
            security=Security(
                network=NetworkAccess.allowlist,
                permissions=frozenset({"gmail:drafts:write"}),
                secret_refs=frozenset({"GMAIL_OAUTH_TOKEN"}),
                approval_required=True,
            ),
            limits=ResourceLimits(timeout_seconds=60),
            tests=_TESTS,
            tags={"future"},
        ),
    ]
