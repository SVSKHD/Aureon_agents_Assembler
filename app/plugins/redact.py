"""Redaction and size bounding for everything the plugin runtime persists or returns
(docs/platform/EXECUTION_TRACING.md, "What is stored").

Two profiles:

* ``preview`` (input previews, orch event details, step summaries): key-based redaction with the
  full sensitive-word list (including a bare ``key``), every value pattern including the generic
  long-hex / long-base64 "looks like a secret" patterns, and depth/size bounds. Previews are for
  humans; losing a hash in a preview costs nothing.
* ``data`` (the stored execution output, which later steps can reference): key-based redaction
  of unambiguous credential names and the *prefixed* token patterns only (bearer, sk-, ghp_,
  JWT, PEM...). Generic entropy patterns are not applied, because they would corrupt legitimate
  data such as a sha256 a plugin computed. No depth/size bounding: size is enforced separately.

Both profiles also redact the credentials of a URL (``scheme://user:pass@host`` keeps the
scheme and host) and replace U+0000, which Postgres text/JSONB cannot store, with U+FFFD.

Redaction never raises and never mutates its input.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

REDACTED = "[REDACTED]"
Profile = Literal["preview", "data"]

# Words that make a key sensitive when they appear as one of its segments.
_STRONG_WORDS = frozenset(
    {
        "password", "passwd", "passphrase", "secret", "secrets", "token", "apikey",
        "authorization", "cookie", "cookies", "credential", "credentials", "privatekey",
        "signature", "jwt", "bearer", "otp", "pin", "pwd", "passcode", "dsn",
    }
)  # fmt: skip
_PREVIEW_WORDS = _STRONG_WORDS | {"key", "auth", "session", "sessionid", "pass"}
# Joined forms checked on the whole lower-cased key without separators.
_JOINED = (
    "apikey", "accesstoken", "refreshtoken", "privatekey", "clientsecret", "secretkey",
    "connectionstring", "connstring", "databaseurl",
)  # fmt: skip
# A key whose LAST segment is one of these describes a quantity, not a credential
# ("token_count", "max_tokens" is fine anyway: "tokens" is not "token").
_BENIGN_LAST = frozenset({"count", "counts", "total", "len", "length", "size", "limit", "budget"})

_SPLIT = re.compile(r"[^a-zA-Z0-9]+|(?<=[a-z0-9])(?=[A-Z])")

# Prefixed credential formats: applied in both profiles.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,30}://)[^\s/?#@]+@")
_STRONG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{8,}=*"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/]{8,}={0,2}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token)\s*[=:]\s*[^\s&;,]{4,}"),
)
# Generic "looks random" secrets: previews only.
_WEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[0-9a-fA-F]{40,}\b"),
    re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/_-]*[0-9])(?=[A-Za-z0-9+/_-]*[A-Z])"
               r"(?=[A-Za-z0-9+/_-]*[a-z])[A-Za-z0-9+/_-]{40,}={0,2}"),
)  # fmt: skip


def _segments(key: str) -> list[str]:
    return [s.lower() for s in _SPLIT.split(key) if s]


def sensitive_key(key: str, profile: Profile = "preview") -> bool:
    segs = _segments(key)
    if not segs:
        return False
    if segs[-1] in _BENIGN_LAST:
        return False
    words = _PREVIEW_WORDS if profile == "preview" else _STRONG_WORDS
    if any(s in words for s in segs):
        return True
    joined = "".join(segs)
    return any(j in joined for j in _JOINED)


def has_nul(value: Any) -> bool:
    """True if U+0000 appears in any string or key of a JSON-like value."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(has_nul(str(k)) or has_nul(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_nul(v) for v in value)
    return False


def scrub_nul(value: Any) -> Any:
    """A copy with U+0000 replaced by U+FFFD in every string and key."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, dict):
        return {scrub_nul(str(k)): scrub_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_nul(v) for v in value]
    return value


# An absolute filesystem path (POSIX, ~/, or a Windows drive) not inside a URL or relative path.
_ABS_PATH = re.compile(r"(?<![\w.:/\\~-])(?:~|[A-Za-z]:)?[/\\](?:[^\s'\"/\\]+[/\\])*([^\s'\"/\\]*)")


def strip_abs_paths(value: Any) -> Any:
    """A copy where every absolute filesystem path in a string keeps only its last component
    (`/srv/x/tests/test_a.py::t` -> `test_a.py::t`). For display of test evidence."""
    if isinstance(value, str):
        return _ABS_PATH.sub(lambda m: m.group(1), value)
    if isinstance(value, dict):
        return {k: strip_abs_paths(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [strip_abs_paths(v) for v in value]
    return value


def redact_text(text: str, profile: Profile = "preview") -> str:
    out = text.replace("\x00", "\ufffd")
    out = _URL_USERINFO.sub(lambda m: m.group(1) + REDACTED + "@", out)
    for p in _STRONG_PATTERNS:
        out = p.sub(REDACTED, out)
    if profile == "preview":
        for p in _WEAK_PATTERNS:
            out = p.sub(REDACTED, out)
    return out


def redact(
    value: Any,
    *,
    profile: Profile = "preview",
    max_depth: int = 6,
    max_items: int = 50,
    max_str: int = 500,
) -> Any:
    """A redacted copy of a JSON-like value. In the preview profile, containers deeper than
    `max_depth` become "[…]", lists/dicts keep `max_items` entries and strings `max_str` chars."""
    bounded = profile == "preview"

    def walk(v: Any, depth: int) -> Any:
        if isinstance(v, str):
            s = redact_text(v, profile)
            if bounded and len(s) > max_str:
                return s[:max_str] + "…"
            return s
        if v is None or isinstance(v, (bool, int, float)):
            return v
        if isinstance(v, dict):
            if bounded and depth >= max_depth:
                return "[…]"
            out: dict[str, Any] = {}
            for i, (k, item) in enumerate(v.items()):
                if bounded and i >= max_items:
                    out["_more"] = len(v) - max_items
                    break
                ks = str(k).replace("\x00", "\ufffd")
                out[ks] = REDACTED if sensitive_key(ks, profile) else walk(item, depth + 1)
            return out
        if isinstance(v, (list, tuple)):
            if bounded and depth >= max_depth:
                return "[…]"
            items = list(v)
            res = [walk(x, depth + 1) for x in (items[:max_items] if bounded else items)]
            if bounded and len(items) > max_items:
                res.append(f"… {len(items) - max_items} more")
            return res
        return walk(str(v), depth)

    try:
        return walk(value, 0)
    except RecursionError:
        return "[…]"


def json_bytes(value: Any) -> int:
    return len(canonical_json(value).encode())


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def bounded_preview(value: Any, max_bytes: int) -> dict[str, Any]:
    """A redacted preview that serialises to at most `max_bytes` (always a JSON object)."""
    wrapped = value if isinstance(value, dict) else {"value": value}
    for items, strs, depth in ((50, 500, 6), (20, 200, 4), (10, 80, 3), (5, 40, 2)):
        red = redact(wrapped, profile="preview", max_items=items, max_str=strs, max_depth=depth)
        if json_bytes(red) <= max_bytes:
            return red  # type: ignore[no-any-return]
    return {"_truncated": True, "_bytes": json_bytes(wrapped)}
