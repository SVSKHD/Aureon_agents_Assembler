"""The built-in deterministic Python capability library (Phase 2).

`builtin_plugins()` is the one list the registry registers: every pure library plugin, the
research and document adapters (in-process wrappers of existing code) and the orchestrator
action descriptions. It is deterministic (fixed module order, then the order each module
declares) and has no duplicate `plugin_id@version`. A Phase 3 version of an existing plugin
is appended after every 1.0.0 (app/plugins/library/bounded.py), never replacing it. Phase 3
contracts live separately in `app.plugins.adapters.future.future_contracts()` and are
registered as drafts.

Docs: docs/platform/SHARED_CAPABILITY_CATALOG.md. Data model and capability vocabulary:
app/plugins/library/types.py.
"""

from __future__ import annotations

from app.plugins.contract import PluginSpec


def builtin_plugins() -> list[PluginSpec]:
    from app.plugins.adapters import documents, orch_actions, research
    from app.plugins.library import (
        analysis,
        bounded,
        ingestion,
        places,
        reporting,
        text,
        transform,
    )

    specs: list[PluginSpec] = []
    for module in (
        ingestion,
        transform,
        analysis,
        text,
        reporting,
        research,
        documents,
        orch_actions,
        bounded,  # Phase 3: 1.1.0 of the regex plugins on the bounded engine (RE2)
        places,
    ):
        specs.extend(module.plugins())
    refs = [s.ref for s in specs]
    if len(set(refs)) != len(refs):
        raise RuntimeError("duplicate built-in plugin id@version")
    return specs


__all__ = ["builtin_plugins"]
