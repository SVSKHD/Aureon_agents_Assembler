# ruff: noqa: F811
from __future__ import annotations

import pytest

from tests.graph_kit import GCtx, definition, drain, gctx, publish, start, step, steps_by_key  # noqa: F401

pytestmark = pytest.mark.db


async def test_smoke(gctx: GCtx) -> None:
    d = definition(
        "t.smoke",
        [
            step("a", "test.graph.add", inputs={"x": 1}),
            step(
                "b",
                "test.graph.add",
                depends_on=["a"],
                input_refs={"x": "step:a.value"},
                inputs={"y": 2},
            ),
            step(
                "c",
                "test.graph.add",
                depends_on=["a"],
                input_refs={"x": "step:a.value"},
                inputs={"y": 3},
            ),
            step("d", "test.graph.total", depends_on=["b", "c"], inputs={"values": [1]}),
        ],
    )
    await publish(gctx, d)
    t = await start(gctx, "t.smoke")
    done = await drain(gctx, t.id)
    s = await steps_by_key(gctx, t.id)
    print({k: (v.status, v.error_code, v.output) for k, v in s.items()})
    assert done.status == "succeeded"
