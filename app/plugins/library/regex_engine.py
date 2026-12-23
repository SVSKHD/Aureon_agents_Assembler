"""The bounded regular-expression engine for plugin patterns (Phase 3, P2-D3).

Phase 2 guarded user patterns for Python's backtracking `re` (no backreferences, no nested
quantifiers, a per-item text budget): the worst case was bounded by input length only.
Phase 3 versions use RE2 (`google-re2`), an automata engine whose matching time is linear
in the text for every pattern, so no pattern can backtrack catastrophically and no timeout
is needed (a timeout would make the outcome depend on machine load: not deterministic).

Rules:
* RE2 syntax only. A pattern RE2 cannot compile (backreferences, lookaround, possessive or
  atomic groups, conditionals) is refused with a plugin error: `unsupported_regex` when it
  is valid for Python's `re` (the feature is the problem) and `bad_regex` otherwise. There
  is never a fallback to the backtracking engine.
* `\\d`, `\\w`, `\\s` and `\\b` are ASCII in RE2 (Unicode in Python `re`); `.` and classes
  still match any Unicode character. Plugin descriptions say so.
* Bounded memory: each compiled program is capped at `MAX_PROGRAM_BYTES`; patterns are at
  most 500 characters; each item scanned is at most `MAX_SCAN_CHARS` characters.
* When `google-re2` is not installed the bounded versions refuse (`regex_engine_unavailable`)
  rather than run on another engine.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from app.plugins.library.common import MAX_PATTERN_CHARS, fail

MAX_SCAN_CHARS = 100_000  # linear time: one budget for every pattern
MAX_PROGRAM_BYTES = 8 << 20  # RE2 max_mem per compiled pattern
ENGINE = "re2"
_INLINE_FLAGS = {"ignorecase": "i", "multiline": "m", "dotall": "s"}


class BoundedPattern:
    """Same surface as common.SafePattern (`compiled` + `check`), on RE2."""

    __slots__ = ("compiled", "max_text")

    def __init__(self, compiled: Any, max_text: int = MAX_SCAN_CHARS) -> None:
        self.compiled = compiled
        self.max_text = max_text

    def check(self, text: str) -> None:
        if len(text) > self.max_text:
            fail(
                "text_too_long_for_pattern",
                f"a pattern may scan at most {self.max_text} characters per item",
            )


def _re2() -> Any:
    try:
        import re2  # type: ignore[import-untyped]
    except ImportError:  # pragma: no cover - the dependency is part of the image
        fail("regex_engine_unavailable", "the bounded regex engine (RE2) is not installed")
    return re2


def _valid_python_regex(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except (re.error, RecursionError, OverflowError):
        return False
    return True


def bounded_regex(
    pattern: str, flags: Sequence[str] = (), *, need_groups: bool = False
) -> BoundedPattern:
    """Compile a user pattern on RE2 (linear-time matching) or refuse it."""
    if not pattern or len(pattern) > MAX_PATTERN_CHARS:
        fail("bad_regex", f"pattern must be 1..{MAX_PATTERN_CHARS} characters")
    unknown = [f for f in flags if f not in _INLINE_FLAGS]
    if unknown:
        fail("bad_regex", "unknown flag")
    re2 = _re2()
    opts = re2.Options()
    opts.log_errors = False
    opts.max_mem = MAX_PROGRAM_BYTES
    inline = "".join(sorted({_INLINE_FLAGS[f] for f in flags}))
    source = f"(?{inline}){pattern}" if inline else pattern
    try:
        compiled = re2.compile(source, options=opts)
    except Exception:  # re2.error carries the pattern text: never echoed
        if _valid_python_regex(pattern):
            fail(
                "unsupported_regex",
                "the bounded engine (RE2) does not support this pattern: no backreferences, "
                "lookaround, possessive or atomic groups",
            )
        fail("bad_regex", "pattern does not compile")
    if need_groups and not compiled.groupindex:
        fail("bad_regex", "pattern needs at least one named group (?P<name>...)")
    return BoundedPattern(compiled)


__all__ = ["ENGINE", "MAX_SCAN_CHARS", "BoundedPattern", "bounded_regex"]
