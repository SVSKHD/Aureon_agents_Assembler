"""Phase 5 (B-13): `migrate --rollback-plan` decides whether a failed deploy may put the
database back on its own. Only keep_data migrations may be undone automatically; anything
else (unmarked, irreversible, unknown, unexpected) blocks and the owner decides."""

from __future__ import annotations

from typing import Any

import pytest

from app.workers import migrate
from app.workers.migrate import KEEP_DATA, rollback_plan


def keep(_: Any) -> str:
    return KEEP_DATA


def test_nothing_to_undo_is_automatic() -> None:
    plan = rollback_plan(["0054"], "0054")
    assert plan["automatic"] and plan["steps"] == []


def test_unmarked_migrations_block_and_are_named() -> None:
    plan = rollback_plan(["0054"], "0052")
    assert not plan["automatic"]
    assert [s["revision"] for s in plan["steps"]] == ["0054", "0053"]  # newest first
    assert "0054" in plan["reason"] and "0053" in plan["reason"]


def test_keep_data_steps_are_automatic() -> None:
    plan = rollback_plan(["0054"], "0052", safety=keep)
    assert plan["automatic"] and plan["reason"] is None
    assert all(s["safety"] == KEEP_DATA for s in plan["steps"])


def test_one_uncertain_step_blocks_the_whole_plan() -> None:
    plan = rollback_plan(["0054"], "0052",
                         safety=lambda r: None if r.revision == "0053" else KEEP_DATA)  # fmt: skip
    assert not plan["automatic"] and plan["reason"].endswith("0053")


@pytest.mark.parametrize("value", ["destructive", "Keep_Data", "", True])
def test_only_the_exact_marker_counts(value: Any) -> None:
    assert not rollback_plan(["0054"], "0053", safety=lambda r: value)["automatic"]


@pytest.mark.parametrize(
    ("applied", "target", "why"),
    [
        (None, "0054", "exactly one revision"),
        ([], "0054", "exactly one revision"),
        (["0054", "0053"], "0052", "exactly one revision"),
        (["9999"], "0054", "unknown to this build"),
        (["0054"], "9999", "unknown to this build"),
        (["0052"], "0054", "not an ancestor"),
    ],
)
def test_unexpected_states_block(applied: list[str] | None, target: str, why: str) -> None:
    plan = rollback_plan(applied, target, safety=keep)
    assert not plan["automatic"] and why in plan["reason"]


def test_no_shipped_migration_claims_keep_data_without_a_db_test() -> None:
    """A migration that opts in must name the DB test that runs its downgrade: the marker is
    a promise the deploy acts on without a human."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(migrate.ALEMBIC_INI)))
    for rev in script.walk_revisions():
        if getattr(rev.module, "ROLLBACK_SAFETY", None) == KEEP_DATA:
            tested_by = getattr(rev.module, "ROLLBACK_TESTED_BY", "")
            assert tested_by.startswith("tests/") and tested_by.endswith("_db.py"), rev.revision
            assert (migrate.ALEMBIC_INI.parent / tested_by).exists(), (rev.revision, tested_by)


def test_downgrade_refuses_a_blocked_plan(monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    async def applied(_: str) -> list[str]:
        return ["0054"]

    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(migrate, "read_applied", applied)
    monkeypatch.setattr(migrate, "alembic", lambda url, *a: ran.append(a) or 0)
    assert migrate.downgrade_to("postgresql+asyncpg://x/y", "0052") == migrate.PLAN_BLOCKED
    assert ran == []  # alembic never called
    assert migrate.PLAN_MARKER in capsys.readouterr().out


def test_downgrade_verifies_where_it_landed(monkeypatch: pytest.MonkeyPatch) -> None:
    states = iter([["0054"], ["0054"]])  # the plan's read, then the verification read

    async def applied(_: str) -> list[str]:
        return next(states)

    monkeypatch.setattr(migrate, "read_applied", applied)
    step = {"revision": "0054", "safety": KEEP_DATA}
    plan = {"automatic": True, "reason": None, "steps": [step]}
    monkeypatch.setattr(migrate, "rollback_plan", lambda a, t: plan)
    monkeypatch.setattr(migrate, "alembic", lambda url, *a: 0)
    assert migrate.downgrade_to("postgresql+asyncpg://x/y", "0053") == 1  # still at 0054
