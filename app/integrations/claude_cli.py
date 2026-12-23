"""The local Claude CLI, used only by the PR reviewer (docs/22-claude-review.md).

This is the single non-Ollama AI path in the project, and it stays behind
CLAUDE_REVIEW_ENABLED. `available()` is true only when the setting is on, the binary resolves
on PATH (or is an absolute path to an executable), and `claude --version` exits 0 within
10 seconds; the answer, good or bad, is cached for 5 minutes.

Every run:
- argv only (`create_subprocess_exec`), never a shell;
- a minimal environment: HOME and PATH, plus the env var names in
  CLAUDE_CLI_ENV_PASSTHROUGH (repo secrets are refused even if listed);
- the prompt on stdin, never in argv;
- a fresh, empty temporary working directory (removed afterwards), so there is nothing in
  the working directory for the CLI to read;
- its own process group, killed as a whole on timeout; output capped.

AI accounting (Phase 2, TD-03; docs/platform/AI_INVOCATION_ATTRIBUTION.md): every model run
(`run()`, not the `--version` check) writes ONE ai.usage row through the same UsageStore as the
API gateways, provider `claude_cli`, budget `reserve`, with the bound trace context and purpose.
Tokens, cost and the answering model come from the CLI's own `--output-format json` envelope
(`usage`, `modelUsage`, `total_cost_usd`) when it reports them; otherwise they are recorded as
unknown (tokens_known / cost_known false), never as zero.

The CLI is RECORD-ONLY against the budgets: nothing is reserved and no cap refuses a run. Its
model and token count are not known before it runs (the CLI picks the model and runs its own
prompt), so there is no honest worst case to reserve, and a refusal here would change when
reviews run (gated today by CLAUDE_REVIEW_ENABLED and the review queue). What it reports is
stored for attribution but is NOT counted by spend() (budget.UNBUDGETED_PROVIDERS): the CLI
runs on the owner's subscription, the reported cost is the API-price equivalent, and counting it
would use up the `reserve` budget that scheduled reports rely on (the existing budgets are kept).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.ai.python_only import check_model_call_allowed
from app.core.config import Settings
from app.core.logging import get_logger

if TYPE_CHECKING:
    from app.ai.budget import Settlement, UsageStore

log = get_logger("integrations.claude_cli")

VERSION_TIMEOUT_S = 10.0
CACHE_SECONDS = 300.0
OUTPUT_CAP = 1024 * 1024
STDERR_CAP = 8 * 1024
# Never passed to the CLI, whatever CLAUDE_CLI_ENV_PASSTHROUGH says.
DENIED_ENV_PREFIXES = (
    "GITHUB_",
    "GH_",
    "DATABASE_",
    "POSTGRES",
    "PG",
    "REDIS",
    "SECRET",
    "DHAN_",
    "MT5_",
    "AWS_",
    "SSH_",
    "GIT_",
    "TRADING_",
    "PAPER_",
    "OPENROUTER_",
    "DISCORD_",
    "SETTINGS_",
)
DENIED_ENV = frozenset({"SECRET_KEY", "DATABASE_URL", "REDIS_URL", "LD_PRELOAD", "PYTHONPATH"})
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


@dataclass(frozen=True, slots=True)
class CLIResult:
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True, slots=True)
class Availability:
    available: bool
    reason: str | None  # disabled | cli_missing | version_failed | version_timeout
    version: str | None
    path: str | None
    checked_at: float


# (argv, stdin, limit seconds, env, cwd) -> result
Runner = Callable[
    [Sequence[str], bytes | None, float, Mapping[str, str], Path], Awaitable[CLIResult]
]


def allowed_env_name(name: str) -> bool:
    return (
        bool(_ENV_NAME.match(name))
        and name not in DENIED_ENV
        and not name.upper().startswith(DENIED_ENV_PREFIXES)
        and name not in ("HOME", "PATH")
    )


def cli_env(settings: Settings, source: Mapping[str, str] | None = None) -> dict[str, str]:
    """HOME, PATH and the allowed passthrough names, nothing else."""
    src = os.environ if source is None else source
    env = {k: src[k] for k in ("HOME", "PATH") if k in src}
    for name in settings.CLAUDE_CLI_ENV_PASSTHROUGH:
        if not allowed_env_name(name):
            log.warning("claude_cli_env_refused", name=name)
            continue
        if name in src:
            env[name] = src[name]
    return env


def _cap(raw: bytes, cap: int) -> str:
    text = raw[:cap].decode("utf-8", "replace")
    return text + ("\n…[truncated]" if len(raw) > cap else "")


async def run_subprocess(
    argv: Sequence[str],
    stdin: bytes | None,
    limit_s: float,
    env: Mapping[str, str],
    cwd: Path,
) -> CLIResult:
    """Run argv (no shell) in its own process group; kill the group on timeout."""
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=dict(env),
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    try:
        async with asyncio.timeout(limit_s):
            out, err = await proc.communicate(stdin)
    except TimeoutError:
        timed_out = True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        out, err = await proc.communicate()
    return CLIResult(
        None if timed_out else proc.returncode,
        _cap(out or b"", OUTPUT_CAP),
        _cap(err or b"", STDERR_CAP),
        int((time.monotonic() - started) * 1000),
        timed_out,
    )


# --- usage accounting (TD-03) ------------------------------------------------------------------

CLI_PROVIDER = "claude_cli"
CLI_BUDGET = "reserve"
CLI_AGENT = "claude_review"
CLI_DEFAULT_MODEL = "cli-default"  # no --model in CLAUDE_CLI_ARGS: the CLI chose


@dataclass(frozen=True, slots=True)
class CLIUsage:
    """What the CLI's JSON envelope says a run used. None = not reported (unknown)."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: Decimal | None = None
    model: str | None = None
    is_error: bool = False
    subtype: str | None = None


def _int(v: Any) -> int:
    return int(v) if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0 else 0


def _envelope(stdout: str) -> dict[str, Any] | None:
    try:
        outer: Any = json.loads(stdout)
    except ValueError:
        return None
    if isinstance(outer, list):  # stream-json collected: the last result event
        results = [e for e in outer if isinstance(e, dict) and e.get("type") == "result"]
        outer = results[-1] if results else None
    return outer if isinstance(outer, dict) else None


def cli_usage(stdout: str) -> CLIUsage:
    """Usage from `claude -p --output-format json`: `modelUsage` (per model: inputTokens,
    outputTokens, cacheReadInputTokens, cacheCreationInputTokens) preferred, else `usage`
    (input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens);
    cost from `total_cost_usd`. The answering model is the one with the most output."""
    env = _envelope(stdout)
    if env is None:
        return CLIUsage()
    is_error = bool(env.get("is_error"))
    subtype = str(env["subtype"])[:32] if env.get("subtype") is not None else None
    tokens: tuple[int, int, int, int] | None = None
    model: str | None = None
    per_model = env.get("modelUsage")
    if isinstance(per_model, dict) and per_model:
        totals = [0, 0, 0, 0]
        best = -1
        for name, u in per_model.items():
            if not isinstance(u, dict):
                continue
            row = (
                _int(u.get("inputTokens")),
                _int(u.get("outputTokens")),
                _int(u.get("cacheReadInputTokens")),
                _int(u.get("cacheCreationInputTokens")),
            )
            totals = [a + b for a, b in zip(totals, row, strict=True)]
            if row[1] > best:
                best, model = row[1], str(name)[:64]
        if best >= 0:
            tokens = (totals[0], totals[1], totals[2], totals[3])
    usage = env.get("usage")
    if tokens is None and isinstance(usage, dict) and "output_tokens" in usage:
        tokens = (
            _int(usage.get("input_tokens")),
            _int(usage.get("output_tokens")),
            _int(usage.get("cache_read_input_tokens")),
            _int(usage.get("cache_creation_input_tokens")),
        )
    cost: Decimal | None = None
    raw_cost = env.get("total_cost_usd")
    if isinstance(raw_cost, int | float | str) and not isinstance(raw_cost, bool):
        try:
            cost = Decimal(str(raw_cost)).quantize(Decimal("0.000001"))
        except InvalidOperation:
            cost = None
        if cost is not None and (not cost.is_finite() or cost < 0):
            cost = None
    if tokens is None:
        return CLIUsage(cost_usd=cost, model=model, is_error=is_error, subtype=subtype)
    return CLIUsage(*tokens, cost_usd=cost, model=model, is_error=is_error, subtype=subtype)


def requested_model(args: Sequence[str]) -> str:
    """`--model X` / `--model=X` in CLAUDE_CLI_ARGS, else CLI_DEFAULT_MODEL."""
    for i, a in enumerate(args):
        if a == "--model" and i + 1 < len(args):
            return args[i + 1][:64] or CLI_DEFAULT_MODEL
        if a.startswith("--model="):
            return a.split("=", 1)[1][:64] or CLI_DEFAULT_MODEL
    return CLI_DEFAULT_MODEL


def settlement_of(res: CLIResult | None, *, cancelled: bool = False) -> Settlement:
    """One CLI run as an ai.usage settlement: real numbers only where the CLI reported them."""
    from app.ai.budget import Settlement

    if res is None:  # cancelled before an answer
        return Settlement(
            outcome="error", error="cancelled" if cancelled else "no_result",
            tokens_known=False, cost_known=False,
        )  # fmt: skip
    u = cli_usage(res.stdout) if not res.timed_out else CLIUsage()
    tokens_known = u.output_tokens is not None
    error: str | None = None
    if res.timed_out:
        error = "timeout"
    elif res.exit_code != 0:
        error = f"exit_{res.exit_code}"
    elif u.is_error:
        error = f"cli_{u.subtype or 'error'}"
    return Settlement(
        outcome="error" if error else "ok",
        input_tokens=u.input_tokens or 0,
        output_tokens=u.output_tokens or 0,
        cache_read_tokens=u.cache_read_tokens or 0,
        cache_write_tokens=u.cache_write_tokens or 0,
        cost_usd=u.cost_usd if u.cost_usd is not None else Decimal(0),
        latency_ms=res.duration_ms,
        stop_reason=u.subtype,
        error=error,
        response_model=u.model,
        tokens_known=tokens_known,
        cost_known=u.cost_usd is not None,
    )


def resolve_binary(path: str, env_path: str | None) -> str | None:
    """The absolute path of the CLI, or None when it does not resolve to an executable."""
    if not path or "\x00" in path:
        return None
    return shutil.which(path, path=env_path)


class ClaudeCLI:
    def __init__(
        self,
        settings: Settings,
        *,
        runner: Runner | None = None,
        clock: Callable[[], float] = time.monotonic,
        store: UsageStore | None = None,
    ) -> None:
        self.settings = settings
        self.store = store  # ai.usage accounting; run(store=...) overrides
        self.runner: Runner = runner or run_subprocess
        self.clock = clock
        self._cached: Availability | None = None
        self._lock = asyncio.Lock()
        self.invocations = 0  # every process started (version checks included)

    def invalidate(self) -> None:
        self._cached = None

    async def _invoke(self, argv: Sequence[str], stdin: bytes | None, limit_s: float) -> CLIResult:
        env = cli_env(self.settings)
        workdir = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="claude-review-"))
        self.invocations += 1
        try:
            return await self.runner(argv, stdin, limit_s, env, workdir)
        finally:
            await asyncio.to_thread(shutil.rmtree, workdir, True)

    async def availability(self, *, force: bool = False) -> Availability:
        now = self.clock()
        if not self.settings.CLAUDE_REVIEW_ENABLED:
            return Availability(False, "disabled", None, None, now)
        async with self._lock:
            c = self._cached
            if c is not None and not force and now - c.checked_at < CACHE_SECONDS:
                return c
            self._cached = await self._check(now)
            return self._cached

    async def _check(self, now: float) -> Availability:
        env_path = cli_env(self.settings).get("PATH")
        binary = resolve_binary(self.settings.CLAUDE_CLI_PATH, env_path)
        if binary is None:
            log.warning("claude_cli_missing", path=self.settings.CLAUDE_CLI_PATH)
            return Availability(False, "cli_missing", None, None, now)
        try:
            res = await self._invoke([binary, "--version"], None, VERSION_TIMEOUT_S)
        except OSError as exc:
            log.warning("claude_cli_unrunnable", error=type(exc).__name__)
            return Availability(False, "version_failed", None, binary, now)
        if res.timed_out:
            return Availability(False, "version_timeout", None, binary, now)
        if res.exit_code != 0:
            log.warning("claude_cli_version_failed", exit_code=res.exit_code)
            return Availability(False, "version_failed", None, binary, now)
        version = (res.stdout.strip().splitlines() or [""])[0][:100] or None
        return Availability(True, None, version, binary, now)

    async def available(self) -> bool:
        return (await self.availability()).available

    async def run(
        self,
        prompt: str,
        binary: str,
        *,
        limit_s: float | None = None,
        store: UsageStore | None = None,
        agent: str = CLI_AGENT,
    ) -> CLIResult:
        """Send `prompt` on stdin to `binary` with CLAUDE_CLI_ARGS. The caller checks
        availability (and gets `binary` from it) first. With a usage store (here or on the
        instance) the run is recorded in ai.usage (module docstring); a process that could
        not start (OSError) made no model call and is not recorded."""
        check_model_call_allowed("claude_cli.run")
        argv = [binary, *self.settings.CLAUDE_CLI_ARGS]
        default = self.settings.CLAUDE_REVIEW_TIMEOUT_SECONDS
        limit = float(limit_s if limit_s is not None else default)
        usage_store = store if store is not None else self.store
        if usage_store is None:
            return await self._invoke(argv, prompt.encode("utf-8"), limit)
        res: CLIResult | None = None
        cancelled = False
        try:
            res = await self._invoke(argv, prompt.encode("utf-8"), limit)
            return res
        except asyncio.CancelledError:
            cancelled = True
            raise
        except OSError:
            res = None
            raise
        finally:
            if res is not None or cancelled:
                await self._record(usage_store, agent, res, cancelled)

    async def _record(
        self, store: UsageStore, agent: str, res: CLIResult | None, cancelled: bool
    ) -> None:
        settled = settlement_of(res, cancelled=cancelled)
        try:
            await asyncio.shield(
                store.record(
                    agent=agent,
                    budget=CLI_BUDGET,
                    model=requested_model(self.settings.CLAUDE_CLI_ARGS),
                    provider=CLI_PROVIDER,
                    settlement=settled,
                )
            )
        except Exception as exc:  # accounting must never fail the review itself
            log.error("claude_cli_usage_not_recorded", error=type(exc).__name__)
        log.info(
            "ai_call",
            provider=CLI_PROVIDER,
            agent=agent,
            outcome=settled.outcome,
            response_model=settled.response_model,
            tokens_known=settled.tokens_known,
            cost_known=settled.cost_known,
            cost_usd=str(settled.cost_usd),
            latency_ms=settled.latency_ms,
            error=settled.error,
        )


__all__ = [
    "Availability",
    "CLIResult",
    "CLIUsage",
    "ClaudeCLI",
    "allowed_env_name",
    "cli_env",
    "cli_usage",
    "requested_model",
    "resolve_binary",
    "run_subprocess",
    "settlement_of",
]
