"""Runtime enforcement of Python-only execution (Phase 3, PHASE_3_CONTRACTS.md section 5).

While a step of a `python_only` run executes, every model-call entry point refuses before it
reaches a provider. The scope is a contextvar, so it follows asyncio tasks and
`asyncio.to_thread` (contextvars are copied) and covers indirect calls through other
capabilities. Entry points call `check_model_call_allowed(label)` as their first statement
(ClaudeGateway.call, HttpTextProvider.stream, the Anthropic SDK message endpoints,
ClaudeCLI.run).

This is a production code path, not a test guard: `app.ai.attribution.forbid_model_calls`
stays as the test-only patching guard.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Callable, Iterator
from dataclasses import dataclass

_SCOPE: contextvars.ContextVar[PythonOnlyScope | None] = contextvars.ContextVar(
    "aureon_python_only_scope", default=None
)
_listeners: list[Callable[[PythonOnlyScope, str], None]] = []


@dataclass(frozen=True, slots=True)
class PythonOnlyScope:
    run_id: str | None
    step_id: str | None
    plugin_ref: str | None


class PythonOnlyViolation(RuntimeError):
    """A model call was attempted inside a Python-only scope."""

    def __init__(self, entrypoint: str) -> None:
        super().__init__(f"model call refused: python-only execution ({entrypoint})")
        self.entrypoint = entrypoint


@contextlib.contextmanager
def python_only_scope(
    *, run_id: str | None = None, step_id: str | None = None, plugin_ref: str | None = None
) -> Iterator[PythonOnlyScope]:
    scope = PythonOnlyScope(run_id, step_id, plugin_ref)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def current_scope() -> PythonOnlyScope | None:
    return _SCOPE.get()


def on_violation(listener: Callable[[PythonOnlyScope, str], None]) -> None:
    """Register a listener (the executor records a policy violation on the execution)."""
    if listener not in _listeners:
        _listeners.append(listener)


def check_model_call_allowed(entrypoint: str) -> None:
    scope = _SCOPE.get()
    if scope is None:
        return
    for listener in list(_listeners):
        with contextlib.suppress(Exception):
            listener(scope, entrypoint)
    raise PythonOnlyViolation(entrypoint)


__all__ = [
    "PythonOnlyScope",
    "PythonOnlyViolation",
    "check_model_call_allowed",
    "current_scope",
    "on_violation",
    "python_only_scope",
]
