# ruff: noqa: E501  (markdown table rows and the regenerate command are long by nature)
"""The generated capability catalogue doc matches the registered plugin specs."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_catalogue_doc_is_current() -> None:
    spec = importlib.util.spec_from_file_location(
        "plugin_catalogue", ROOT / "scripts/ops/plugin-catalogue.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    doc = (ROOT / "docs/platform/phase2/SHARED_CAPABILITY_CATALOG.md").read_text()
    assert doc == mod.render(), (
        "regenerate: python scripts/ops/plugin-catalogue.py > docs/platform/phase2/SHARED_CAPABILITY_CATALOG.md"
    )
