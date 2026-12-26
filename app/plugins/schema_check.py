"""JSON Schema validation with linear-time regular expressions (Phase 3, security review SR-01).

Imported plugin schemas are author-controlled, and so is a sandboxed plugin's output. The
stock `jsonschema` validators evaluate `pattern`, `patternProperties` and the pattern part
of `additionalProperties` with Python's backtracking `re`, in the worker process: a pattern
such as `^(a+)+$` against a crafted string would stall the orchestrator worker's event loop.

Here those three keywords run on RE2 (`google-re2`, the engine of
app/plugins/library/regex_engine.py): matching is linear in the text, compiled programs are
memory-capped, and a pattern RE2 cannot compile makes the *schema* invalid (fail closed). No
other keyword uses regular expressions (the `format` checker is not enabled).
"""

from __future__ import annotations

import functools
from collections.abc import Iterator, Mapping
from typing import Any

MAX_PATTERN_CHARS = 1_000
MAX_PROGRAM_BYTES = 8 << 20


class UnsupportedPattern(ValueError):
    """A schema pattern RE2 cannot compile (or longer than MAX_PATTERN_CHARS)."""


@functools.lru_cache(maxsize=256)
def _compiled(pattern: str) -> Any:
    import re2  # type: ignore[import-untyped]

    if not isinstance(pattern, str) or len(pattern) > MAX_PATTERN_CHARS:
        raise UnsupportedPattern("pattern too long")
    opts = re2.Options()
    opts.log_errors = False
    opts.max_mem = MAX_PROGRAM_BYTES
    try:
        return re2.compile(pattern, options=opts)
    except Exception:  # re2.error carries the pattern text: never echoed
        raise UnsupportedPattern("pattern not supported by the bounded engine") from None


def _search(pattern: str, text: str) -> bool:
    return _compiled(pattern).search(text) is not None


def _pattern(validator: Any, patrn: str, instance: Any, schema: Mapping[str, Any]) -> Iterator[Any]:
    from jsonschema.exceptions import ValidationError

    if validator.is_type(instance, "string") and not _search(patrn, instance):
        yield ValidationError("string does not match the schema pattern")


def _pattern_properties(
    validator: Any, pp: Mapping[str, Any], instance: Any, schema: Mapping[str, Any]
) -> Iterator[Any]:
    if not validator.is_type(instance, "object"):
        return
    for patrn, subschema in pp.items():
        for k, v in instance.items():
            if _search(patrn, k):
                yield from validator.descend(v, subschema, path=k, schema_path=patrn)


def _additional_properties(
    validator: Any, aP: Any, instance: Any, schema: Mapping[str, Any]
) -> Iterator[Any]:
    from jsonschema.exceptions import ValidationError

    if not validator.is_type(instance, "object"):
        return
    props = schema.get("properties", {})
    patterns = list(schema.get("patternProperties", {}))
    extras = [k for k in instance if k not in props and not any(_search(p, k) for p in patterns)]
    if validator.is_type(aP, "object"):
        for extra in extras:
            yield from validator.descend(instance[extra], aP, path=extra)
    elif not aP and extras:
        yield ValidationError(f"{len(extras)} additional properties are not allowed")


def _check_patterns(node: Any, depth: int = 0) -> None:
    """Compile every pattern of a schema up front: an unsupported one invalidates it."""
    if depth > 64:
        raise UnsupportedPattern("schema too deep")
    if isinstance(node, Mapping):
        p = node.get("pattern")
        if isinstance(p, str):
            _compiled(p)
        pp = node.get("patternProperties")
        if isinstance(pp, Mapping):
            for k in pp:
                _compiled(k)
        for v in node.values():
            _check_patterns(v, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _check_patterns(v, depth + 1)


def bounded_validator(schema: dict[str, Any]) -> Any:
    """A validator for `schema` whose regex keywords run on RE2. Raises jsonschema's
    SchemaError for an invalid schema and UnsupportedPattern for a pattern RE2 refuses."""
    import jsonschema

    base = jsonschema.validators.validator_for(schema, default=jsonschema.Draft202012Validator)
    base.check_schema(schema)
    _check_patterns(schema)
    # types-jsonschema leaves validators.extend unannotated (stub limitation)
    cls = jsonschema.validators.extend(  # type: ignore[no-untyped-call]
        base,
        {
            "pattern": _pattern,
            "patternProperties": _pattern_properties,
            "additionalProperties": _additional_properties,
        },
    )
    return cls(schema)


__all__ = ["UnsupportedPattern", "bounded_validator"]
