"""Pure checks of the Phase 2 demo definitions (app/plugins/demos.py) and the evidence
script's database-URL guard. No database."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from app.core.config import Settings
from app.plugins import demos
from app.plugins.library import builtin_plugins

ROOT = Path(__file__).resolve().parents[1]
SPECS = {s.ref: s for s in builtin_plugins()}


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "phase2_demo_report", ROOT / "scripts" / "ops" / "phase2-demo-report.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("workflow_id", list(demos.DEFINITIONS))
def test_definitions_pin_existing_builtins_within_limits(workflow_id: str) -> None:
    defn = demos.definition(workflow_id)
    limit = Settings.model_fields["ORCH_TASK_MAX_STEPS"].default
    assert 1 <= len(defn.steps) <= limit
    keys: set[str] = set()
    for st in defn.steps:
        spec = SPECS.get(st.plugin)  # exact "<id>@<x.y.z>", never a range or "latest"
        assert spec is not None and spec.handler is not None, st.plugin
        spec.config_model.model_validate(st.config)
        for ref in st.input_refs.values():
            assert ref.removeprefix("step:").split(".")[0] in keys, (st.key, ref)
        keys.add(st.key)
    step, name = demos.CONTENT_STEP[workflow_id]
    assert demos.run_inputs(workflow_id, "x") == {step: {name: "x"}}


def test_common_plugins_are_shared_across_workflows() -> None:
    shared = demos.shared_plugins()
    primary = demos.shared_plugins([demos.PRODUCTS, demos.FLIGHTS, demos.CANDLES])
    assert len(shared) >= 9 and len(primary) >= 7
    for ref in ("data.table.dedupe@1.0.0", "data.table.filter@1.0.0",
                "analysis.stats.summary@1.0.0", "data.datetime.normalize@1.0.0"):  # fmt: skip
        assert ref in primary


def test_flights_xlsx_parses_to_the_json_columns() -> None:
    import base64
    import uuid

    from app.plugins.contract import PluginContext

    content = (ROOT / "tests" / "fixtures" / "plugins" / "flights.json").read_text()
    b64 = demos.flights_xlsx_base64(content)
    assert base64.b64decode(b64).startswith(b"PK")
    spec = SPECS["data.excel.parse@1.0.0"]
    assert spec.handler is not None
    ctx = PluginContext(
        execution_id=uuid.UUID(int=1), correlation_id=uuid.UUID(int=2), plugin_ref=spec.ref
    )
    out = spec.handler(
        ctx,
        spec.input_model.model_validate({"content_base64": b64}),
        spec.config_model.model_validate({}),
    )
    assert [c.name for c in out.table.columns] == list(demos.FLIGHT_COLUMNS)
    assert len(out.table.rows) == 6


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://u:p@10.1.2.3:5432/aureon_test",
        "postgresql+asyncpg://u:p@db.example.com:5432/aureon_demo",
        "postgresql+asyncpg://u:p@127.0.0.1:5432/aureon",
        "postgresql+asyncpg://u:p@localhost:5432/production",
        "mysql://u:p@localhost/test",
        "not a url",
    ],
)
def test_report_script_refuses_non_test_databases(url: str) -> None:
    mod = _script()
    with pytest.raises(mod.UnsafeDatabase) as err:
        mod.check_url(url)
    assert "p@" not in str(err.value)  # never echoes the URL


def test_report_script_accepts_local_test_databases() -> None:
    mod = _script()
    for url in (
        "postgresql+asyncpg://u:p@127.0.0.1:55591/aureon_p2demo_test",
        "postgresql://u:p@localhost:5432/p2_scratch",
    ):
        assert mod.check_url(url).startswith("postgresql+asyncpg://")
