"""Deterministic recommender: inference, exclusions, ranking, segments (no DB, no LLM)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.music import recommend
from app.music.recommend import infer, score
from app.schemas.music import RecommendIn


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def track(n: int, cats: list[str], **kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": _id(n),
        "title": f"Track {n}",
        "provider": "pixabay",
        "categories": cats,
        "moods": [],
        "energy": Decimal("0.4"),
        "bpm": Decimal("100"),
        "instrumental": True,
        "duration_ms": 120_000,
        "segments": [
            {
                "start_ms": 12_000,
                "end_ms": 22_000,
                "duration_ms": 10_000,
                "score": 0.9,
                "label": "peak",
            },
            {
                "start_ms": 30_000,
                "end_ms": 45_000,
                "duration_ms": 15_000,
                "score": 0.85,
                "label": "steady",
            },
            {
                "start_ms": 40_000,
                "end_ms": 70_000,
                "duration_ms": 30_000,
                "score": 0.8,
                "label": "build",
            },
        ],
        "analysis": {},
        "licence_status": "allowed",
        "commercial_use": True,
        "licence_evidence": {"document_url": "https://example.com/licence.pdf"},
        "licence_expires_at": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def library() -> list[SimpleNamespace]:
    return [
        track(1, ["upbeat"], energy=Decimal("0.85"), moods=["energetic", "playful"]),
        track(2, ["nature-water", "ambient"], moods=["calm"], energy=Decimal("0.3")),
        track(3, ["luxury", "corporate"], moods=["elegant"], energy=Decimal("0.4")),
        track(4, ["technology"], moods=["inspiring"], energy=Decimal("0.55")),
        track(5, ["acoustic"], moods=["uplifting"], energy=Decimal("0.5")),
        track(6, ["cinematic"], moods=["inspiring"], energy=Decimal("0.6")),
        track(7, ["chill"], moods=["calm"], energy=Decimal("0.35")),
        track(8, ["motivational", "upbeat"], energy=Decimal("0.8")),
        track(9, ["nature-water", "luxury"], moods=["calm", "elegant"], energy=Decimal("0.35")),
        track(10, ["ambient"], analysis={"suggested_categories": ["nature-water"]}),
    ]


AQUAKART = RecommendIn(
    title="Aquakart RO water purifier",
    description="Premium RO + UV water purifiers for pure, clean drinking water at home.",
    product_category="Water purifiers",
    brand_tone="premium, calm",
    target_duration_seconds=15,
)


def ids(items: list[recommend.Scored]) -> list[uuid.UUID]:
    return [s.track.id for s in items]


def run(req: RecommendIn, tracks: list[SimpleNamespace] | None = None, **kw: Any) -> list[Any]:
    return score(
        tracks if tracks is not None else library(),  # type: ignore[arg-type]
        req,
        recent=kw.get("recent", set()),
        usage_counts=kw.get("usage", {}),
        client_slug=kw.get("client", "aquakart"),
    )


def test_infer_water_purifier() -> None:
    weights, moods, energy = infer(AQUAKART)
    assert next(iter(weights)) == "nature-water"
    assert weights["nature-water"] == 1.0
    assert weights["technology"] > 0.3 and weights["luxury"] > 0.2
    assert "calm" in moods and "elegant" in moods
    assert energy is not None and energy < 0.45


def test_infer_explicit_and_moods() -> None:
    w, _, e = infer(RecommendIn(title="Diwali sale offers", categories=["cinematic"]))
    assert w["cinematic"] == 1.0 and w["upbeat"] <= 0.5
    assert e is not None and e >= 0.65
    assert infer(RecommendIn(title="xyz"))[0] == {}
    assert infer(RecommendIn(title="Softeners and filters"))[0]["nature-water"] == 1.0
    assert infer(RecommendIn(mood="calm"))[2] == 0.3
    assert infer(RecommendIn(mood="energetic"))[2] == 0.8
    assert infer(RecommendIn(title="water"))[2] is None


def test_aquakart_ranks_water_and_luxury_first() -> None:
    out = run(AQUAKART)
    top = ids(out[:3])
    assert top[0] == _id(9)  # nature-water + luxury, calm/elegant, instrumental
    assert set(top) <= {_id(2), _id(3), _id(9), _id(10)}
    assert ids(out)[-1] in {_id(1), _id(8)}  # high-energy upbeat sinks for Aquakart
    assert all(0.0 <= s.score <= 1.0 for s in out)
    assert any("nature-water" in r for r in out[0].reasons)


def test_previously_used_and_recent_excluded() -> None:
    req = AQUAKART.model_copy(update={"previously_used": [_id(9)]})
    out = run(req, recent={_id(2)})
    assert _id(9) not in ids(out) and _id(2) not in ids(out)
    keep = AQUAKART.model_copy(update={"exclude_recent": False})
    assert _id(2) in ids(run(keep, recent={_id(2)}))


def test_non_commercial_excluded() -> None:
    lib = library()
    lib[8].commercial_use = False  # track 9
    lib[1].licence_evidence = {}  # track 2: no evidence
    lib[2].licence_expires_at = datetime.now(UTC) - timedelta(days=1)  # track 3: expired
    lib[3].licence_status = "unknown"  # track 4
    out = ids(run(AQUAKART, lib))
    assert not {_id(9), _id(2), _id(3), _id(4)} & set(out)
    relaxed = AQUAKART.model_copy(update={"commercial_only": False})
    assert {_id(9), _id(2), _id(3), _id(4)} <= set(ids(run(relaxed, lib)))


def test_vocals_excluded_when_instrumental_only() -> None:
    lib = library()
    lib[8].instrumental = False
    lib[1].instrumental = None
    out = run(AQUAKART, lib)
    assert _id(9) not in ids(out)
    unknown = next(s for s in out if s.track.id == _id(2))
    full = run(AQUAKART)
    assert unknown.score < next(s for s in full if s.track.id == _id(2)).score
    with_vocals = run(AQUAKART.model_copy(update={"instrumental_only": False}), lib)
    assert _id(9) in ids(with_vocals)


def test_usage_penalty_and_tie_break() -> None:
    a = track(20, ["ambient"])
    b = track(21, ["ambient"])
    req = RecommendIn(title="spa")
    assert ids(run(req, [b, a])) == [_id(20), _id(21)]  # equal: by id
    out = run(req, [a, b], usage={_id(20): 2})
    assert ids(out) == [_id(21), _id(20)]
    assert any("Used 2 times" in r for r in out[1].reasons)


def test_deterministic_across_runs() -> None:
    first = [(s.track.id, s.score, s.segment) for s in run(AQUAKART)]
    for _ in range(3):
        lib = list(reversed(library()))
        assert [(s.track.id, s.score, s.segment) for s in run(AQUAKART, lib)] == first


@pytest.mark.parametrize("seconds", [10, 12, 15, 30, 45])
def test_top5_segments_match_target(seconds: int) -> None:
    req = AQUAKART.model_copy(update={"target_duration_seconds": seconds})
    out = run(req)[:5]
    assert len(out) == 5
    for s in out:
        seg = s.segment
        assert seg["duration_ms"] == seconds * 1000
        assert 0 <= seg["start_ms"] and seg["end_ms"] <= s.track.duration_ms


def test_short_track_loops() -> None:
    short = track(30, ["nature-water"], duration_ms=8_000, segments=[])
    out = run(AQUAKART, [short])
    assert out[0].segment == {
        "start_ms": 0,
        "end_ms": 8_000,
        "duration_ms": 8_000,
        "score": 0.0,
        "label": "full",
    }
    assert any("loop" in r for r in out[0].reasons)


def test_ai_order_parsing() -> None:
    assert recommend._parse_order("Here: [3, 1]", 3) == [2, 0, 1]
    assert recommend._parse_order("[9, 2, 2]", 3) == [1, 0, 2]
    assert recommend._parse_order("no idea", 3) is None


async def test_ai_rerank_failure_falls_back() -> None:
    class Boom:
        configured = True

        async def call(self, **_: Any) -> Any:
            raise RuntimeError("budget refused")

    settings = SimpleNamespace(AI_TIMEOUT_SECONDS=1, AI_MODEL_ROUTER="m")
    head = run(AQUAKART)[:3]
    with pytest.raises(RuntimeError):
        await recommend._ai_rerank(settings, Boom(), AQUAKART, head)  # type: ignore[arg-type]

    class Good:
        configured = True

        async def call(self, **kw: Any) -> Any:
            assert kw["max_tokens"] <= 300 and kw["agent"] == "music"
            return SimpleNamespace(text="[2,1,3]")

    out = await recommend._ai_rerank(settings, Good(), AQUAKART, head)  # type: ignore[arg-type]
    assert out is not None and ids(out) == [ids(head)[1], ids(head)[0], ids(head)[2]]


async def test_recommend_end_to_end_with_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.music import library as lib_mod
    from app.music.contracts import Viewer

    tracks = library()

    class FakeResult:
        def all(self) -> list[Any]:
            return tracks

    class FakeDb:
        async def scalars(self, _stmt: Any) -> FakeResult:
            return FakeResult()

    class FakeLibrary:
        def __init__(self, db: Any, settings: Any) -> None:
            pass

        async def recent_track_ids(self, client_id: uuid.UUID, days: int) -> set[uuid.UUID]:
            return {_id(9), _id(1)}

        async def usage_summary(self, ids_: Any, client_id: Any = None) -> dict[Any, Any]:
            return {_id(3): (4, None)}

    monkeypatch.setattr(lib_mod, "LibraryService", FakeLibrary)

    class Boom:
        configured = True

        async def call(self, **_: Any) -> Any:
            raise RuntimeError("no budget")

    settings = SimpleNamespace(
        MUSIC_RECENT_USE_DAYS=14, MUSIC_RECOMMEND_AI=True, AI_TIMEOUT_SECONDS=1, AI_MODEL_ROUTER="m"
    )
    viewer = Viewer(client_id=uuid.uuid4(), client_slug="aquakart", scopes=frozenset())
    req = AQUAKART.model_copy(update={"use_ai": True, "previously_used": [_id(1)]})
    rec = await recommend.recommend(FakeDb(), settings, req, viewer, gateway=Boom())  # type: ignore[arg-type]
    assert rec.strategy == "deterministic"
    assert rec.excluded_recent == 1  # track 9 (track 1 was excluded as previously used)
    assert len(rec.items) == 5
    assert _id(9) not in ids(rec.items) and _id(1) not in ids(rec.items)
    assert rec.inferred_categories[0] == "nature-water"
