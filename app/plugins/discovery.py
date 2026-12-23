"""Deterministic capability discovery (docs/platform/PLUGIN_REGISTRY.md, "Discovery").

No LLM, no embeddings: filters over registered version rows plus a JSON-schema compatibility
check, with a total, stable order.

Filters: capability tag (exact, or prefix on a dot boundary: `text` matches `text.normalize`),
category, lifecycle (default: executable states), permissions available (the plugin's
permissions must be a subset), side effect, determinism.

Schema compatibility (`accepts`: a producer's output JSON schema). A consumer version is
compatible when EVERY required property of its input schema is present in the producer's
output properties with a compatible JSON type:

* types are read from `type`, `anyOf`/`oneOf` (union of members) and local `$ref` into `$defs`;
* `integer` is accepted where `number` is; a consumer property with no type constraint accepts
  anything; a producer property with no type information satisfies only an unconstrained one;
* arrays additionally compare `items` types when both sides declare them;
* `null` on the producer side must be accepted by the consumer (Optional -> required is not ok).

Score = 2 x matched required properties + 1 x matched optional properties. A consumer with no
matched property at all (score 0) is not listed: it does not consume this output.

Order: exact capability match first, then score (desc), then reuse = distinct runs that
executed the version (desc), then plugin id, then version (semver desc).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugins import Plugin, PluginExecution, PluginVersion
from app.plugins.contract import EXECUTABLE_STATES
from app.plugins.registry import semver_key

JSON_TYPES = frozenset({"string", "number", "integer", "boolean", "object", "array", "null"})


@dataclass(frozen=True, slots=True)
class Candidate:
    plugin_id: str
    version: str
    name: str
    category: str
    capabilities: tuple[str, ...]
    lifecycle: str
    permissions: tuple[str, ...]
    side_effect: str
    determinism: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    reuse: int = 0


@dataclass(frozen=True, slots=True)
class Match:
    candidate: Candidate
    exact_capability: bool
    score: int
    matched: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Query:
    capability: str | None = None
    category: str | None = None
    lifecycles: frozenset[str] = frozenset(s.value for s in EXECUTABLE_STATES)
    permissions: frozenset[str] | None = None  # None = do not filter
    side_effect: str | None = None
    determinism: str | None = None
    accepts: dict[str, Any] | None = None  # a producer's output schema


# --- schema helpers ---------------------------------------------------------------------------


def _deref(node: dict[str, Any], root: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/") and depth < 8:
        target = (root.get("$defs") or {}).get(ref.split("/")[-1])
        if isinstance(target, dict):
            return _deref(target, root, depth + 1)
    return node


def types_of(node: dict[str, Any] | None, root: dict[str, Any]) -> frozenset[str] | None:
    """JSON types a schema node admits; None = unconstrained."""
    if not isinstance(node, dict):
        return None
    node = _deref(node, root)
    t = node.get("type")
    if isinstance(t, str) and t in JSON_TYPES:
        return frozenset({t})
    if isinstance(t, list):
        return frozenset(x for x in t if x in JSON_TYPES) or None
    for key in ("anyOf", "oneOf"):
        members = node.get(key)
        if isinstance(members, list):
            acc: set[str] = set()
            for m in members:
                mt = types_of(m, root)
                if mt is None:
                    return None
                acc |= mt
            return frozenset(acc)
    if "const" in node or "enum" in node:
        vals = node.get("enum") or [node.get("const")]
        acc2 = set()
        for v in vals:
            acc2.add(
                "string" if isinstance(v, str)
                else "boolean" if isinstance(v, bool)
                else "integer" if isinstance(v, int)
                else "number" if isinstance(v, float)
                else "null" if v is None
                else "object" if isinstance(v, dict)
                else "array"
            )  # fmt: skip
        return frozenset(acc2)
    return None


def _accepts(consumer: frozenset[str] | None, producer: frozenset[str] | None) -> bool:
    if consumer is None:
        return True
    if producer is None:
        return False
    widened = set(consumer) | ({"integer"} if "number" in consumer else set())
    return producer <= widened


def property_compatible(
    cnode: dict[str, Any], croot: dict[str, Any], pnode: dict[str, Any], proot: dict[str, Any]
) -> bool:
    ct, pt = types_of(cnode, croot), types_of(pnode, proot)
    if not _accepts(ct, pt):
        return False
    if ct is not None and pt is not None and "array" in ct and pt == frozenset({"array"}):
        ci = _deref(cnode, croot).get("items")
        pi = _deref(pnode, proot).get("items")
        if isinstance(ci, dict) and isinstance(pi, dict):
            return _accepts(types_of(ci, croot), types_of(pi, proot))
    return True


def compatibility(
    consumer_input: dict[str, Any], producer_output: dict[str, Any]
) -> tuple[int, tuple[str, ...]] | None:
    """(score, matched property names) or None when a required input is not satisfied."""
    cprops = consumer_input.get("properties") or {}
    pprops = producer_output.get("properties") or {}
    required = [r for r in consumer_input.get("required") or [] if isinstance(r, str)]
    matched: list[str] = []
    score = 0
    for name in required:
        if name not in pprops or not property_compatible(
            cprops.get(name) or {}, consumer_input, pprops[name], producer_output
        ):
            return None
        matched.append(name)
        score += 2
    for name, node in sorted(cprops.items()):
        if name in required or name not in pprops:
            continue
        if property_compatible(node, consumer_input, pprops[name], producer_output):
            matched.append(name)
            score += 1
    if score == 0:
        return None
    return score, tuple(matched)


# --- ranking ----------------------------------------------------------------------------------


def capability_match(tags: Iterable[str], wanted: str) -> tuple[bool, bool]:
    """(matches, exact)."""
    exact = any(t == wanted for t in tags)
    prefix = any(t.startswith(wanted + ".") for t in tags)
    return exact or prefix, exact


def rank(candidates: Iterable[Candidate], q: Query) -> list[Match]:
    out: list[Match] = []
    for c in candidates:
        if c.lifecycle not in q.lifecycles:
            continue
        if q.category and c.category != q.category:
            continue
        if q.side_effect and c.side_effect != q.side_effect:
            continue
        if q.determinism and c.determinism != q.determinism:
            continue
        if q.permissions is not None and not set(c.permissions) <= q.permissions:
            continue
        exact = False
        if q.capability:
            ok, exact = capability_match(c.capabilities, q.capability)
            if not ok:
                continue
        score: int = 0
        matched: tuple[str, ...] = ()
        if q.accepts is not None:
            comp = compatibility(c.input_schema, q.accepts)
            if comp is None:
                continue
            score, matched = comp
        out.append(Match(c, exact, score, matched))
    out.sort(key=lambda m: (m.candidate.plugin_id, _neg_semver(m.candidate.version)))
    out.sort(key=lambda m: (not m.exact_capability, -m.score, -m.candidate.reuse))
    return out


def _neg_semver(v: str) -> tuple[int, int, int]:
    a, b, c = semver_key(v)
    return (-a, -b, -c)


# --- database ---------------------------------------------------------------------------------


async def reuse_counts(
    db: AsyncSession, *, user_id: uuid.UUID | None = None
) -> dict[tuple[str, str], int]:
    """Distinct runs (and run-less correlation ids) that executed each version, counted over
    `user_id`'s own executions (a non-admin must not learn other users' activity), or over
    everyone's when `user_id` is None (admins only)."""
    stmt = (
        select(
            PluginExecution.plugin_id,
            PluginExecution.plugin_version,
            func.count(func.distinct(PluginExecution.correlation_id)),
        )
        .where(PluginExecution.status != "refused")
        .group_by(PluginExecution.plugin_id, PluginExecution.plugin_version)
    )
    if user_id is not None:
        stmt = stmt.where(PluginExecution.user_id == user_id)
    rows = (await db.execute(stmt)).all()
    return {(p, v): int(n) for p, v, n in rows}


async def load_candidates(db: AsyncSession, *, user_id: uuid.UUID | None = None) -> list[Candidate]:
    reuse = await reuse_counts(db, user_id=user_id)
    rows = (
        await db.execute(
            select(PluginVersion, Plugin).join(Plugin, Plugin.id == PluginVersion.plugin_id)
        )
    ).all()
    return [
        Candidate(
            plugin_id=v.plugin_id,
            version=v.version,
            name=p.name,
            category=p.category,
            capabilities=tuple(sorted(p.capabilities or [])),
            lifecycle=v.lifecycle,
            permissions=tuple(sorted(v.permissions or [])),
            side_effect=v.side_effect,
            determinism=v.determinism,
            input_schema=v.input_schema or {},
            output_schema=v.output_schema or {},
            reuse=reuse.get((v.plugin_id, v.version), 0),
        )
        for v, p in rows
    ]


async def discover(db: AsyncSession, q: Query, *, user_id: uuid.UUID | None = None) -> list[Match]:
    """Ranking and the reported reuse use the SAME counts: the caller's own (`user_id`), or
    everyone's for an admin (`user_id=None`)."""
    return rank(await load_candidates(db, user_id=user_id), q)
