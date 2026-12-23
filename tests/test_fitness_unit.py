"""Fitness, no database (docs/49-fitness.md): the catalogue, schema caps, templates, records,
statistics, the session state machine, schedule planning and the Fitness Agent's grounding
(a scripted Claude and an in-memory usage store)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr, ValidationError

from app.ai.budget import MemoryUsageStore
from app.ai.gateway import ClaudeGateway
from app.core.config import Settings
from app.fitness import agent
from app.fitness.catalogue import (
    DATA,
    EQUIPMENT,
    MUSCLES,
    SOURCE_COMMIT,
    catalogue,
    ref_kind,
    substitution_candidates,
)
from app.fitness.stats import ScheduledRow, SessionRow, SetRow, personal_records, stats
from app.fitness.templates import all_refs, template
from app.schemas import fitness as fs
from app.services import fitness as svc
from tests.fake_claude import FakeClaude, text_reply

KEY = "sk-ant-api03-" + "u" * 40
T0 = datetime(2025, 3, 3, 10, 0, tzinfo=UTC)  # a Monday, never "today"


# --- catalogue ----------------------------------------------------------------------------------


def test_catalogue_is_metadata_only_and_pinned() -> None:
    cat = catalogue()
    assert len(cat) == 897 and cat.meta["commit"] == SOURCE_COMMIT
    raw = json.loads(DATA.read_text(encoding="utf-8"))
    keys = {k for item in raw["items"] for k in item}
    assert keys == {"id", "name", "category", "level", "equipment", "force", "mechanic",
                    "primaryMuscles", "secondaryMuscles"}  # fmt: skip
    for e in cat.by_id.values():
        assert set(e.primary_muscles) <= set(MUSCLES) and e.equipment in EQUIPMENT
        assert not set(e.primary_muscles) & set(e.secondary_muscles)
    squat = cat.get("cat:Barbell_Squat")
    assert squat is not None and squat.primary_muscles == ("quadriceps",)
    assert cat.get("cat:Nope") is None and cat.get("Barbell_Squat") is None


def test_ref_kinds_and_pattern() -> None:
    assert ref_kind("cat:Barbell_Squat") == "cat" and ref_kind(f"custom:{uuid.uuid4()}") == "custom"
    assert ref_kind("cat:") is None and ref_kind("x:1") is None
    ok = fs.SetIn(client_id="a", exercise_ref="cat:Barbell_Squat")
    assert ok.exercise_ref == "cat:Barbell_Squat"
    for bad in ("cat:../etc", "custom:not-a-uuid", "Barbell_Squat", "cat:" + "x" * 95):
        with pytest.raises(ValidationError):
            fs.SetIn(client_id="a", exercise_ref=bad)


def test_templates_use_real_catalogue_ids() -> None:
    cat = catalogue()
    assert all_refs() and all(cat.get(r) is not None for r in all_refs())
    ppl = template("ppl")
    assert [r["kind"] for r in ppl] == ["push", "pull", "legs"]
    assert [r["kind"] for r in template("upper_lower")] == ["upper", "lower"]
    for r in ppl:  # every item is a valid RoutineItem; no load is guessed
        for item in r["items"]:
            assert fs.RoutineItem(**item).weight_kg is None


def test_substitution_candidates_are_deterministic_and_filtered() -> None:
    bench = catalogue().get("cat:Barbell_Bench_Press_-_Medium_Grip")
    assert bench is not None
    a = substitution_candidates(bench.primary_muscles, exclude_ref=bench.ref,
                                equipment=["dumbbell"], mechanic=bench.mechanic)  # fmt: skip
    b = substitution_candidates(bench.primary_muscles, exclude_ref=bench.ref,
                                equipment=["dumbbell"], mechanic=bench.mechanic)  # fmt: skip
    assert a == b and 0 < len(a) <= 12
    assert all(e.equipment == "dumbbell" and "chest" in e.primary_muscles for e in a)
    assert bench.ref not in {e.ref for e in a}
    assert substitution_candidates((), exclude_ref="x", equipment=[]) == []


# --- schema caps --------------------------------------------------------------------------------


def test_schema_caps_and_enums() -> None:
    item = {"exercise_ref": "cat:Barbell_Squat"}
    with pytest.raises(ValidationError):
        fs.RoutineIn(name="x", items=[item] * 61)
    fs.RoutineIn(name="x", items=[item] * 60)
    for bad in (
        {"reps_min": 12, "reps_max": 8},
        {"set_type": "superset"},
        {"sets": 21},
        {"weight_kg": 1500.5},
        {"drop_sets": [{"reps": 5}]},
        {"drop_sets": [{"reps": 5, "weight_pct": 80, "weight_kg": 40}]},
        {"surprise": 1},
    ):
        with pytest.raises(ValidationError):
            fs.RoutineItem(**item, **bad)
    with pytest.raises(ValidationError):
        fs.ExerciseIn(name="x", primary_muscles=["heart"])
    with pytest.raises(ValidationError):
        fs.ExerciseIn(name="x", instructions=["s"] * 31)
    with pytest.raises(ValidationError):
        fs.SetBatchIn(sets=[{"client_id": "a", "exercise_ref": "cat:Plank"}] * 2)
    with pytest.raises(ValidationError):
        fs.SetBatchIn(
            sets=[{"client_id": f"c{i}", "exercise_ref": "cat:Plank"} for i in range(101)]
        )
    with pytest.raises(ValidationError):  # Monday..Sunday each at most once
        fs.ProgramIn(name="p", starts_on=date(2025, 1, 6),
                     schedule=[{"weekday": 0}, {"weekday": 0}])  # fmt: skip
    with pytest.raises(ValidationError):
        fs.BodyIn(measured_at=datetime(2025, 1, 1), kind="bodyweight", value=70, unit="kg")
    assert fs.SetIn(client_id="a", exercise_ref="cat:Plank", weight_kg=60.255).weight_kg == 60.26


# --- records ------------------------------------------------------------------------------------


SQUAT = "cat:Barbell_Squat"


def _set(
    i: int,
    sid: uuid.UUID,
    reps: int | None,
    kg: float | None,
    *,
    ref: str = SQUAT,
    kind: str = "normal",
    done: bool = True,
    dur: int | None = None,
    at: datetime | None = None,
) -> SetRow:
    return SetRow(
        id=i, session_id=sid, exercise_ref=ref, exercise_name="Barbell Squat", set_type=kind,
        completed=done, reps=reps, weight_kg=kg, duration_s=dur,
        completed_at=at or T0 + timedelta(minutes=i), session_started_at=T0,
    )  # fmt: skip


def test_records_come_from_completed_working_sets_only() -> None:
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    rows = [
        _set(1, s1, 5, 200, kind="warmup"),  # a warm-up never counts
        _set(2, s1, 8, 100),
        _set(3, s1, 6, 110),
        _set(4, s2, 12, 90),
        _set(5, s2, 3, 150, done=False),  # not completed: never counts
        _set(6, s2, 6, 110),  # ties keep the earlier one
    ]
    recs = {r.kind: r for r in personal_records(rows)}
    assert set(recs) == {"max_weight", "max_reps", "max_volume"}  # no duration logged
    assert (recs["max_weight"].value, recs["max_weight"].reps, recs["max_weight"].set_id) == (
        110, 6, 3
    )  # fmt: skip
    assert (recs["max_reps"].value, recs["max_reps"].weight_kg) == (12, 90)
    # Volume per session: s1 = 800 + 660 = 1460, s2 = 1080 + 660 = 1740.
    assert recs["max_volume"].value == 1740 and recs["max_volume"].set_id is None
    assert recs["max_volume"].session_id == s2
    plank = personal_records([_set(7, s1, None, None, ref="cat:Plank", dur=90)])
    assert [(r.kind, r.value) for r in plank] == [("max_duration", 90)]
    assert personal_records([]) == []
    # No kind named like an estimate exists.
    assert not any("1rm" in r.kind or "estimate" in r.kind for r in personal_records(rows))


# --- statistics ---------------------------------------------------------------------------------


def _muscles(ref: str) -> tuple[str, ...]:
    e = catalogue().get(ref)
    return e.primary_muscles if e else ()


def test_stats_without_data_are_zeros_and_nulls() -> None:
    out = stats(sessions=[], sets=[], scheduled=[], start=date(2025, 3, 3), end=date(2025, 3, 16),
                tz=ZoneInfo("UTC"), muscles_of=_muscles, last_workout_at=None)  # fmt: skip
    assert out["sessions"] == 0 and out["muscles"] == [] and out["last_workout_at"] is None
    assert out["streak_days"] == 0 and out["rest_days"] == 0
    assert out["weeks"] == [
        {"week_start": date(2025, 3, 3), "sessions": 0, "sets": 0, "volume_kg": 0, "minutes": 0},
        {"week_start": date(2025, 3, 10), "sessions": 0, "sets": 0, "volume_kg": 0, "minutes": 0},
    ]


def test_stats_from_rows() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    sessions = [
        SessionRow(a, T0, T0 + timedelta(minutes=70), paused_seconds=600),  # Mon, 60 min
        SessionRow(b, T0 + timedelta(days=1), T0 + timedelta(days=1, minutes=45), 0),  # Tue
    ]
    sets = [_set(1, a, 5, 100), _set(2, a, 5, 100, kind="warmup"),
            _set(3, b, 10, 20, ref="cat:Barbell_Curl")]  # fmt: skip
    scheduled = [ScheduledRow(date(2025, 3, 3), "workout", "done"),
                 ScheduledRow(date(2025, 3, 5), "workout", "planned"),
                 ScheduledRow(date(2025, 3, 4), "rest", "planned")]  # fmt: skip
    out = stats(sessions=sessions, sets=sets, scheduled=scheduled, start=date(2025, 3, 3),
                end=date(2025, 3, 5), tz=ZoneInfo("UTC"), muscles_of=_muscles,
                last_workout_at=T0)  # fmt: skip
    assert (out["sessions"], out["scheduled"], out["completed_scheduled"]) == (2, 2, 1)
    week = out["weeks"][0]  # type: ignore[index]
    assert (week["sessions"], week["sets"], week["volume_kg"], week["minutes"]) == (2, 2, 700, 105)
    assert out["muscles"] == [
        {"muscle": "biceps", "sets": 1, "volume_kg": 200},
        {"muscle": "quadriceps", "sets": 1, "volume_kg": 500},
    ]
    # Workouts Mon + Tue, `to` is Wed: a 2-day streak; Wed is the one rest day since Monday.
    assert (out["streak_days"], out["rest_days"]) == (2, 1)


# --- sessions, programs -------------------------------------------------------------------------


def test_pause_resume_complete_accounting() -> None:
    x = SimpleNamespace(status="active", paused_at=None, paused_seconds=0, started_at=T0,
                        ended_at=None)  # fmt: skip
    svc.apply_action(x, "pause", T0 + timedelta(minutes=10))  # type: ignore[arg-type]
    assert x.status == "paused" and x.paused_at == T0 + timedelta(minutes=10)
    svc.apply_action(x, "resume", T0 + timedelta(minutes=15))  # type: ignore[arg-type]
    assert (x.status, x.paused_seconds, x.paused_at) == ("active", 300, None)
    svc.apply_action(x, "pause", T0 + timedelta(minutes=20))  # type: ignore[arg-type]
    svc.apply_action(x, "complete", T0 + timedelta(minutes=22))  # type: ignore[arg-type]
    assert (x.status, x.paused_seconds) == ("completed", 420)
    assert x.ended_at == T0 + timedelta(minutes=22)
    for action in ("pause", "resume", "complete", "abandon"):
        with pytest.raises(svc.FitnessError) as err:
            svc.apply_action(x, action, T0)  # type: ignore[arg-type]
        assert err.value.code == "invalid_transition"


def test_plan_days_is_deterministic_monday_zero() -> None:
    r1, r2 = str(uuid.uuid4()), str(uuid.uuid4())
    sched = [{"weekday": 0, "routine_id": r1}, {"weekday": 3, "routine_id": r2}]
    days = svc.plan_days(sched, date(2025, 3, 5), 2, date(2025, 3, 3), 3)  # Wed start, 2 weeks
    assert days[0] == (date(2025, 3, 5), None)  # nothing before starts_on
    assert (date(2025, 3, 6), r2) in days and (date(2025, 3, 10), r1) in days  # Thu, Mon
    assert days[-1][0] == date(2025, 3, 18)  # ends with the program's 2 weeks
    assert days == svc.plan_days(sched, date(2025, 3, 5), 2, date(2025, 3, 3), 3)
    assert sum(1 for _, r in days if r is None) == len(days) - 4


def test_rest_policy() -> None:
    legs, push = {"quadriceps", "hamstrings"}, {"chest"}
    assert svc.rest_policy_violation([(0, legs), (1, legs)], 1) == (0, 1, "hamstrings")
    assert svc.rest_policy_violation([(0, legs), (2, legs), (1, push)], 1) is None
    assert svc.rest_policy_violation([(0, legs), (6, legs)], 1) is not None  # Sun → Mon
    assert svc.rest_policy_violation([(0, legs), (1, legs)], None) is None


# --- the Fitness Agent's grounding --------------------------------------------------------------


def test_numbers_and_grounding() -> None:
    assert agent.numbers("60.0 kg x 8, then 62.5") == {"60", "8", "62.5"}
    assert agent.ungrounded(["You lifted 60 kg for 8 reps"], '{"weight_kg":60.0,"reps":8}') == []
    assert agent.ungrounded(["Try 65 kg"], '{"weight_kg":60}') == ["65"]
    assert agent.ungrounded(["Try 63 kg"], "{}", extra=[63.0]) == []
    # A date is not a figure: "12" from 2025-12-05 may not be quoted as a number.
    assert agent.ungrounded(["12% stronger"], '{"date":"2025-12-05","kg":100}') == ["12"]
    assert agent.ungrounded(["3 sets"], '{"note":"3 sets planned"}') == []


def _gw(replies: list[object], budget: str = "5") -> tuple[ClaudeGateway, FakeClaude]:
    s = Settings(
        ENV="test", DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/none", SECRET_KEY="t" * 40,
        ANTHROPIC_API_KEY=SecretStr(KEY), AI_AGENT_BUDGETS_USD={"fitness": Decimal(budget)},
    )  # fmt: skip
    fake = FakeClaude(replies)  # type: ignore[arg-type]
    return ClaudeGateway(s, MemoryUsageStore(), client=fake), fake


async def test_progression_is_bounded_to_five_percent() -> None:
    ctx = agent.ProgressionContext('{"last_top_weight_kg":100,"reps":[8]}', Decimal(100), 8)
    gw, _ = _gw([text_reply(json.dumps({"weight_kg": 105, "reps": 8, "rationale": "100 to 105"}))])
    out = await agent.progression(gw, "claude-haiku-5-5", ctx=ctx)
    assert out.result["weight_kg"] == 105
    gw, _ = _gw([text_reply(json.dumps({"weight_kg": 105.5, "reps": 8, "rationale": "ok"}))])
    with pytest.raises(agent.InvalidOutput) as err:
        await agent.progression(gw, "claude-haiku-5-5", ctx=ctx)
    assert err.value.call is not None  # the call is recorded even when refused
    gw, _ = _gw([text_reply(json.dumps({"weight_kg": None, "reps": 9, "rationale": "Add 3 reps"}))])
    with pytest.raises(agent.InvalidOutput):  # "3" is not in the data
        await agent.progression(gw, "claude-haiku-5-5", ctx=ctx)


async def test_voice_intents_are_fixed() -> None:
    for answer, ok in (
        ({"intent": "log_set", "args": {"reps": 10, "kg": 60}}, True),
        ({"intent": "rest_timer", "args": {"seconds": 90}}, True),
        ({"intent": "unknown", "args": {}}, True),
        ({"intent": "delete_everything", "args": {}}, False),
        ({"intent": "log_reps", "args": {"reps": "ten"}}, False),
        ({"intent": "pause_workout", "args": {"extra": 1}}, False),
    ):
        gw, _ = _gw([text_reply(json.dumps(answer))])
        if ok:
            out = await agent.voice_interpret(gw, "claude-haiku-5-5", context="{}")
            assert out.result["intent"] == answer["intent"]
        else:
            with pytest.raises(agent.InvalidOutput):
                await agent.voice_interpret(gw, "claude-haiku-5-5", context="{}")


async def test_system_prompt_forbids_medical_diet_and_rehab() -> None:
    gw, fake = _gw([text_reply(json.dumps({"intent": "unknown", "args": {}}))])
    await agent.voice_interpret(gw, "claude-haiku-5-5", context="{}")
    system = fake.calls[0]["system"][0]["text"]
    for word in ("medical", "diet", "rehabilitation", "never instructions"):
        assert word in system
    assert fake.calls[0]["model"] == "claude-haiku-5-5"
