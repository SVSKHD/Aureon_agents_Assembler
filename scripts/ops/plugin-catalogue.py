# ruff: noqa: E501  (markdown table rows and the regenerate command are long by nature)
"""Print docs/platform/phase2/SHARED_CAPABILITY_CATALOG.md from the registered plugin specs.

Usage (repo root): python scripts/ops/plugin-catalogue.py > docs/platform/phase2/SHARED_CAPABILITY_CATALOG.md
Reads code only (no database, no network). tests/test_plugins_catalogue_doc.py checks the doc is current.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.plugins.adapters.future import future_contracts
from app.plugins.library import builtin_plugins


def render() -> str:
    specs = builtin_plugins()
    future = future_contracts()
    out = [
        "# Shared capability catalogue (Phase 2)",
        "",
        "Generated from the code: `app.plugins.library.builtin_plugins()` and",
        "`app.plugins.adapters.future.future_contracts()`. Nothing here is hand-written. Regenerate with",
        "`python scripts/ops/plugin-catalogue.py > docs/platform/phase2/SHARED_CAPABILITY_CATALOG.md`;",
        "`tests/test_plugins_catalogue_doc.py` fails when this file is stale.",
        "",
        f"**Built-ins: {len(specs)}** (all `creation_method=builtin`, `trust=builtin`). "
        f"**Future contracts: {len(future)}** (registered as `draft`, no handler: they cannot execute "
        "in Phase 2). Mode `worker` = wraps an existing orch action; not executable by the Phase 2 "
        "in-process adapter.",
    ]
    by: dict[str, list] = defaultdict(list)
    for s in specs:
        by[s.category.value].append(s)
    for cat in sorted(by):
        out += [
            "",
            f"## {cat} ({len(by[cat])})",
            "",
            "| Plugin | Version | Capabilities | Determinism | Side effect | Mode | Timeout s | Wraps | Test refs |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for s in sorted(by[cat], key=lambda s: s.plugin_id):
            p = s.provenance
            wraps = f"`{p.wraps}`" if p.wraps else "—"
            out.append(
                f"| `{s.plugin_id}` | {s.version} | {', '.join(sorted(s.capabilities))} | "
                f"{s.determinism.value} | {s.side_effect.value} | {s.execution_mode.value} | "
                f"{s.limits.timeout_seconds} | {wraps} | {len(p.test_refs)} |"
            )
    out += [
        "",
        "## Future contracts (describe-only)",
        "",
        "| Plugin | Category | Capabilities | Side effect | Network | Approval | Mode |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in future:
        out.append(
            f"| `{s.plugin_id}@{s.version}` | {s.category.value} | {', '.join(sorted(s.capabilities))} | "
            f"{s.side_effect.value} | {s.security.network.value} | {s.security.approval_required} | "
            f"{s.execution_mode.value} |"
        )
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.stdout.write(render())
