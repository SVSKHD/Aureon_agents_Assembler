"""Runtime enforcement of Python-only execution (Phase 3, PHASE_3_CONTRACTS.md section 5).

While a step of a `python_only` run executes, every model-call entry point refuses before it
reaches a provider. The scope is a contextvar, so it follows asyncio tasks and
`asyncio.to_thread` (contextvars are copied) and covers indirect calls through other
capabilities.

Python 3.12 threads start with an empty context, so the scope would not follow a raw thread
(SR-08). `_install_thread_propagation` closes that: a thread started while a scope is active
(`threading.Thread.start`, `_thread.start_new_thread`) runs with that scope for its whole life,
and `ThreadPoolExecutor.submit` runs each work item in a copy of the submitter's context, so a
pool worker never answers for the context it happened to be created in. Fail closed: a thread
started inside a python-only step keeps refusing model calls after the step ends.

Entry points call `check_model_call_allowed(label)` as their first statement
(ClaudeGateway.call, HttpTextProvider.stream, the Anthropic SDK message endpoints,
ClaudeCLI.run).

This is a production code path, not a test guard: `app.ai.attribution.forbid_model_calls`
stays as the test-only patching guard.
"""

from __future__ import annotations

import _thread
import concurrent.futures
import contextlib
import contextvars
import functools
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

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


_INSTALLED = False


def _with_scope(scope: PythonOnlyScope, fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        token = _SCOPE.set(scope)
        try:
            return fn(*args, **kwargs)
        finally:
            _SCOPE.reset(token)

    return run


def _install_thread_propagation() -> None:
    """Idempotent; runs at import, before any scope can be entered."""
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True

    thread_start = threading.Thread.start

    def start(self: threading.Thread) -> None:
        scope = _SCOPE.get()
        if scope is not None:
            self.run = _with_scope(scope, self.run)  # type: ignore[method-assign]
        thread_start(self)

    threading.Thread.start = start  # type: ignore[method-assign]

    raw_start = _thread.start_new_thread

    def start_new_thread(function: Callable[..., Any], *args: Any, **kwargs: Any) -> int:
        scope = _SCOPE.get()
        if scope is not None:
            function = _with_scope(scope, function)
        return raw_start(function, *args, **kwargs)

    _thread.start_new_thread = start_new_thread
    _thread.start_new = start_new_thread

    pool_submit = concurrent.futures.ThreadPoolExecutor.submit

    # Same signature as Executor.submit (the attribute ThreadPoolExecutor.submit is typed as).
    def submit[**P, T](
        self: concurrent.futures.Executor, fn: Callable[P, T], /, *a: P.args, **kw: P.kwargs
    ) -> concurrent.futures.Future[T]:
        ctx = contextvars.copy_context()  # captured at submit time, as before

        def call() -> T:
            return ctx.run(fn, *a, **kw)

        return pool_submit(self, call)

    concurrent.futures.ThreadPoolExecutor.submit = submit  # type: ignore[method-assign]


_install_thread_propagation()


__all__ = [
    "PythonOnlyScope",
    "PythonOnlyViolation",
    "check_model_call_allowed",
    "current_scope",
    "on_violation",
    "python_only_scope",
]
