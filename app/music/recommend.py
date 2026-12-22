"""Deterministic music recommendations for a piece of content (a product post, a Reel, ...).

`infer` turns the request text into category weights, moods and a target energy with a small
keyword lexicon (no model call). `score` ranks tracks with a documented weighted sum, after hard
exclusions (licence, vocals, repetition). `recommend` loads the viewer's visible ready tracks and
optionally lets Claude re-order the top 10 when MUSIC_RECOMMEND_AI is on and the caller asked;
any failure there falls back silently to the deterministic order. It always works without an
LLM, and the same inputs always give the same ranking.

Safety: commercial eligibility is decided only by `providers.eligible_for_commercial_use`
(default refusal); the AI step can only re-order tracks that already passed every exclusion.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.music.analysis import best_segment
from app.music.contracts import Viewer
from app.plugins.context import AiCategory, AiNecessity, AiPurpose, ai_purpose

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import Settings
    from app.models.music import MusicTrack
    from app.schemas.music import RecommendIn

# --- scoring weights (sum of positive parts = 0.95 before the client preference) -----------
W_CATEGORY = 0.40  # inferred category weights matched by track.categories (+ suggestions x0.5)
W_MOOD = 0.15  # share of inferred moods the track carries (analysis suggestions count half)
W_ENERGY = 0.15  # 1 - |track energy - target| / 0.5
W_DURATION = 0.10  # long enough for the target (+ a stored segment that fits), else loopable
W_INSTRUMENTAL = 0.05  # known instrumental; unknown is penalised when instrumental_only
W_PREMIUM = 0.10  # client preference (Aquakart: premium, calm, clean styles)
USAGE_PENALTY = 0.03  # per earlier use by this client, capped below
USAGE_PENALTY_MAX = 0.15
NEUTRAL = 0.5  # a component with no preference (no target, unknown value)
AI_RERANK_TOP = 10

# --- lexicon ---------------------------------------------------------------------------------
# word stem -> (category weights, moods, target energy or None)
Entry = tuple[dict[str, float], tuple[str, ...], float | None]


def _group(
    words: str, cats: dict[str, float], moods: tuple[str, ...] = (), energy: float | None = None
) -> dict[str, Entry]:
    return {w: (cats, moods, energy) for w in words.split()}


WATER = {"nature-water": 1.0, "technology": 0.6}
LEXICON: dict[str, Entry] = {
    # Aquakart: water purifiers, softeners, RO systems, filters, kitchen and bath water.
    **_group(
        "water purifier purification purify ro uv uf softener soften softening filter "
        "filtration filtered aqua drop droplet mineral minerals hydrate hydration alkaline "
        "drinking tap kitchen bath bathroom shower ozone tds membrane cartridge",
        WATER,
    ),
    **_group("pure purity clean cleanliness fresh freshness crystal clear", WATER, ("calm",)),
    **_group(
        "nature natural ocean sea rain river spring wave eco green earth forest",
        {"nature-water": 1.0, "ambient": 0.4},
        ("calm",),
    ),
    **_group(
        "technology tech smart digital innovation innovative advanced automatic sensor iot "
        "future futuristic app wifi intelligent engineered",
        {"technology": 1.0, "corporate": 0.3},
        ("inspiring",),
    ),
    **_group(
        "premium luxury luxurious elegant elegance designer exclusive sophisticated classy "
        "stylish gold refined",
        {"luxury": 1.0},
        ("elegant",),
        0.4,
    ),
    **_group(
        "sale offer deal discount launch festive festival diwali celebration celebrate flash "
        "limited shop buy",
        {"upbeat": 1.0, "motivational": 0.6},
        ("energetic", "uplifting"),
        0.7,
    ),
    **_group(
        "trust trusted service servicing installation install warranty support certified "
        "guarantee reliable expert quality business company amc",
        {"corporate": 1.0},
        ("serious", "inspiring"),
        0.5,
    ),
    **_group(
        "family home kid child children health healthy wellness care safe safety parent mom",
        {"acoustic": 0.7, "chill": 0.6, "corporate": 0.4},
        ("uplifting", "calm"),
    ),
    **_group(
        "cinematic story journey epic dramatic film trailer",
        {"cinematic": 1.0},
        ("inspiring",),
        0.6,
    ),
    **_group(
        "motivational motivation inspire inspiration success achieve goal power powerful",
        {"motivational": 1.0},
        ("inspiring",),
        0.65,
    ),
    **_group("chill relax relaxing lounge cozy lofi easy", {"chill": 1.0}, ("calm",), 0.35),
    **_group(
        "ambient peaceful serene tranquil meditation spa zen soothing",
        {"ambient": 1.0},
        ("calm",),
        0.25,
    ),
    **_group("acoustic guitar piano folk organic handmade", {"acoustic": 1.0}),
    **_group(
        "upbeat fun happy party dance exciting vibrant",
        {"upbeat": 1.0},
        ("energetic", "playful"),
        0.75,
    ),
    **_group("corporate", {"corporate": 1.0}, ("serious",), 0.5),
    # brand tones and mood words
    **_group("minimal minimalist", {"ambient": 0.8, "luxury": 0.5}, ("elegant",), 0.35),
    **_group("playful", {"upbeat": 0.8}, ("playful",), 0.65),
    **_group("bold", {"motivational": 0.8, "upbeat": 0.6}, ("energetic",), 0.75),
    **_group("calm calming", {"ambient": 0.8, "chill": 0.7}, ("calm",), 0.3),
    **_group("professional", {"corporate": 1.0}, ("serious",), 0.5),
    **_group("energetic energy", {"upbeat": 0.8, "motivational": 0.6}, ("energetic",), 0.8),
    **_group("uplifting", {"motivational": 0.6, "upbeat": 0.5}, ("uplifting",), 0.65),
    **_group("dreamy", {"ambient": 0.8}, ("dreamy",), 0.3),
    **_group("inspiring", {"motivational": 0.8, "cinematic": 0.5}, ("inspiring",), 0.6),
    **_group("serious", {"corporate": 0.6, "cinematic": 0.5}, ("serious",), 0.45),
    **_group("warm", {"acoustic": 0.6, "chill": 0.5}, ("calm", "uplifting"), 0.45),
}

# How much a word counts, by the field it appears in (each word once per field).
FIELD_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("title", 1.0),
    ("description", 0.6),
    ("caption", 0.8),
    ("product_category", 1.2),
    ("brand_tone", 1.0),
    ("mood", 1.3),
)
EXPLICIT_WEIGHT = 1.0  # explicit req.categories; text-derived weights are then halved
PREMIUM_CLIENTS = frozenset({"aquakart"})
PREMIUM_CATEGORIES = frozenset({"luxury", "corporate", "nature-water", "ambient", "cinematic"})

_WORD = re.compile(r"[a-z0-9]+")


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def tokens(text: str | None) -> list[str]:
    """Lower-cased word stems, in order of appearance, each once."""
    if not text:
        return []
    out = [_stem(w) for w in _WORD.findall(text.lower())]
    return list(dict.fromkeys(out))


def _entry(token: str) -> Entry | None:
    return LEXICON.get(token) or LEXICON.get(token + "s")


def infer(req: RecommendIn) -> tuple[dict[str, float], list[str], float | None]:
    """Category weights (0..1, strongest first), moods, target energy (None = no preference)."""
    cats: dict[str, float] = {}
    moods: dict[str, float] = {}
    e_num = 0.0
    e_den = 0.0
    for name, fw in FIELD_WEIGHTS:
        # Within one field a category or mood counts once (its strongest word), so a long
        # description full of product words cannot drown a one-word brand tone.
        fcats: dict[str, float] = {}
        fmoods: set[str] = set()
        for tok in tokens(getattr(req, name, None)):
            entry = _entry(tok)
            if entry is None:
                continue
            ecats, emoods, energy = entry
            for c, w in ecats.items():
                fcats[c] = max(fcats.get(c, 0.0), w)
            fmoods.update(emoods)
            if energy is not None:
                e_num += fw * energy
                e_den += fw
        for c, w in fcats.items():
            cats[c] = cats.get(c, 0.0) + fw * w
        for m in fmoods:
            moods[m] = moods.get(m, 0.0) + fw
    top = max(cats.values(), default=0.0)
    weights = {c: w / top for c, w in cats.items()} if top > 0 else {}
    explicit = list(dict.fromkeys(req.categories or []))
    if explicit:
        weights = {c: w * 0.5 for c, w in weights.items()}
        for c in explicit:
            weights[c] = EXPLICIT_WEIGHT
    weights = {c: round(w, 4) for c, w in weights.items() if w >= 0.05}
    ordered = dict(sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])))
    mtop = max(moods.values(), default=0.0)
    mood_list = [
        m for m, v in sorted(moods.items(), key=lambda kv: (-kv[1], kv[0])) if v >= 0.3 * mtop
    ][:4]
    target = round(e_num / e_den, 3) if e_den > 0 else None
    return ordered, mood_list, target


# --- scoring ---------------------------------------------------------------------------------


@dataclass(slots=True)
class Scored:
    track: MusicTrack
    score: float
    reasons: list[str]
    segment: dict[str, Any]


@dataclass(slots=True)
class Recommendation:
    items: list[Scored]
    inferred_categories: list[str]
    inferred_moods: list[str]
    strategy: str
    excluded_recent: int


def _commercial_ok(track: Any) -> bool:
    try:
        from app.music import providers
    except ImportError:  # pragma: no cover - providers ships with this module
        return False
    try:
        return bool(providers.eligible_for_commercial_use(track))
    except Exception:  # a malformed record is refused, never assumed eligible
        return False


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _strs(v: Any) -> list[str]:
    if not isinstance(v, list | tuple):
        return []
    return [str(x).lower() for x in v if isinstance(x, str)]


def _analysis(track: Any) -> dict[str, Any]:
    a = getattr(track, "analysis", None)
    return a if isinstance(a, dict) else {}


def exclusion(
    track: Any, req: RecommendIn, recent: set[uuid.UUID], previously: set[uuid.UUID]
) -> str | None:
    """Why a track may not be recommended at all, or None."""
    if track.id in previously:
        return "previously_used"
    if req.exclude_recent and track.id in recent:
        return "recent"
    if req.instrumental_only and getattr(track, "instrumental", None) is False:
        return "vocals"
    if req.commercial_only and not _commercial_ok(track):
        return "not_commercial"
    return None


def _score_one(
    track: Any,
    req: RecommendIn,
    weights: dict[str, float],
    moods: list[str],
    target_energy: float | None,
    usage: int,
    client_slug: str | None,
) -> tuple[float, list[str], dict[str, Any]]:
    reasons: list[str] = []
    cats = _strs(getattr(track, "categories", None))
    an = _analysis(track)
    sugg_cats = [c for c in _strs(an.get("suggested_categories")) if c not in cats]

    # category
    if weights:
        ws = sorted(weights.values(), reverse=True)
        denom = ws[0] + 0.5 * (ws[1] if len(ws) > 1 else 0.0)
        m = sum(weights.get(c, 0.0) for c in cats) + 0.5 * sum(
            weights.get(c, 0.0) for c in sugg_cats
        )
        cat_score = min(1.0, m / denom) if denom > 0 else 0.0
        hit = [c for c in cats if c in weights]
        if hit:
            reasons.append("Matches categories: " + ", ".join(hit))
        elif any(c in weights for c in sugg_cats):
            reasons.append("Sounds like: " + ", ".join(c for c in sugg_cats if c in weights))
    else:
        cat_score = NEUTRAL

    # mood
    if moods:
        tm = set(_strs(getattr(track, "moods", None)))
        sm = set(_strs(an.get("suggested_moods"))) - tm
        got = sum(1.0 for m_ in moods if m_ in tm) + sum(0.5 for m_ in moods if m_ in sm)
        mood_score = min(1.0, got / len(moods))
        shared = [m_ for m_ in moods if m_ in tm or m_ in sm]
        if shared:
            reasons.append("Mood: " + ", ".join(shared))
    else:
        mood_score = NEUTRAL

    # energy
    energy = _f(getattr(track, "energy", None))
    if target_energy is not None and energy is not None:
        energy_score = max(0.0, 1.0 - abs(energy - target_energy) / 0.5)
        if energy_score >= 0.7:
            reasons.append(f"Energy {energy:.2f} close to the wanted {target_energy:.2f}")
    else:
        energy_score = NEUTRAL

    # duration and segments
    target_ms = round(req.target_duration_seconds * 1000)
    dur = int(getattr(track, "duration_ms", None) or 0)
    segments = getattr(track, "segments", None)
    segs = segments if isinstance(segments, list) else []
    if dur >= target_ms:
        has_seg = any(
            isinstance(s, dict) and (s.get("duration_ms") or 0) >= target_ms for s in segs
        )
        dur_score = 0.7 + (0.3 if has_seg else 0.0)
        reasons.append(
            f"Has a {req.target_duration_seconds:g} s section"
            if has_seg
            else f"Long enough for {req.target_duration_seconds:g} s"
        )
    elif dur > 0 and dur * 4 >= target_ms:
        dur_score = 0.4
        reasons.append("Shorter than the video; it will loop")
    else:
        dur_score = 0.1

    # instrumental
    inst = getattr(track, "instrumental", None)
    if inst is True:
        inst_score = 1.0
        reasons.append("Instrumental")
    else:  # unknown (vocals are already excluded when instrumental_only)
        inst_score = 0.0 if req.instrumental_only else NEUTRAL

    total = (
        W_CATEGORY * cat_score
        + W_MOOD * mood_score
        + W_ENERGY * energy_score
        + W_DURATION * dur_score
        + W_INSTRUMENTAL * inst_score
    )

    # client preference: Aquakart wants premium, calm, clean music unless it asks otherwise
    if client_slug in PREMIUM_CLIENTS:
        if PREMIUM_CATEGORIES.intersection(cats):
            total += W_PREMIUM
            reasons.append("Fits the premium brand style")
        asked_energy = weights.get("upbeat", 0.0) >= 0.5 or (
            target_energy is not None and target_energy >= 0.65
        )
        if "upbeat" in cats and (energy or 0.0) > 0.7 and not asked_energy:
            total -= W_PREMIUM

    if usage > 0:
        total -= min(USAGE_PENALTY_MAX, USAGE_PENALTY * usage)
        reasons.append(f"Used {usage} time{'s' if usage != 1 else ''} before")

    seg = best_segment(segs, target_ms, dur)
    return round(max(0.0, min(1.0, total)), 4), reasons, seg


def score(
    tracks: Iterable[MusicTrack],
    req: RecommendIn,
    *,
    recent: set[uuid.UUID],
    usage_counts: dict[uuid.UUID, int],
    client_slug: str | None,
) -> list[Scored]:
    """Every eligible track scored, best first; ties by (usage asc, id)."""
    weights, moods, target = infer(req)
    previously = set(req.previously_used or [])
    out: list[tuple[tuple[float, int, str], Scored]] = []
    for t in tracks:
        if exclusion(t, req, recent, previously) is not None:
            continue
        usage = int(usage_counts.get(t.id, 0))
        s, reasons, seg = _score_one(t, req, weights, moods, target, usage, client_slug)
        out.append(((-s, usage, str(t.id)), Scored(track=t, score=s, reasons=reasons, segment=seg)))
    out.sort(key=lambda kv: kv[0])
    return [sc for _, sc in out]


# --- optional AI re-rank ---------------------------------------------------------------------

AI_SYSTEM = (
    "You order background-music candidates for a short marketing video. Reply with only a "
    "JSON array of the candidate numbers, best first, e.g. [3,1,2]. Use every number once."
)


def _ai_prompt(req: RecommendIn, top: Sequence[Scored]) -> str:
    brief = {
        k: getattr(req, k)
        for k in ("title", "product_category", "brand_tone", "mood", "caption")
        if getattr(req, k, None)
    }
    if req.description:
        brief["description"] = req.description[:600]
    if brief.get("caption"):
        brief["caption"] = str(brief["caption"])[:400]
    brief["duration_seconds"] = req.target_duration_seconds
    cands = [
        {
            "n": i + 1,
            "title": str(getattr(s.track, "title", ""))[:80],
            "categories": _strs(getattr(s.track, "categories", None))[:5],
            "moods": _strs(getattr(s.track, "moods", None))[:5],
            "energy": _f(getattr(s.track, "energy", None)),
            "bpm": _f(getattr(s.track, "bpm", None)),
        }
        for i, s in enumerate(top)
    ]
    return json.dumps({"content": brief, "candidates": cands}, ensure_ascii=False)


def _parse_order(text: str, n: int) -> list[int] | None:
    m = re.search(r"\[[\d,\s]*\]", text)
    if not m:
        return None
    try:
        raw = json.loads(m.group(0))
    except ValueError:
        return None
    order: list[int] = []
    for v in raw:
        if isinstance(v, int) and 1 <= v <= n and (v - 1) not in order:
            order.append(v - 1)
    if not order:
        return None
    return order + [i for i in range(n) if i not in order]


async def _ai_rerank(
    settings: Settings, gateway: Any, req: RecommendIn, top: list[Scored]
) -> list[Scored] | None:
    if len(top) < 2 or not getattr(gateway, "configured", False):
        return None
    async with asyncio.timeout(float(getattr(settings, "AI_TIMEOUT_SECONDS", 30)) + 5):
        # An optional re-rank of a list the deterministic scorer already ordered (it is the
        # fallback): none of the specific purposes fits, so `other`, honestly; optional.
        with ai_purpose(AiPurpose.other, AiNecessity.optional, AiCategory.other):
            res = await gateway.call(
                agent="music",
                budget="reserve",
                system=AI_SYSTEM,
                messages=[{"role": "user", "content": _ai_prompt(req, top)}],
                model=settings.AI_MODEL_ROUTER,
                max_tokens=200,
                cache_conversation=False,
            )
    order = _parse_order(str(res.text), len(top))
    if order is None:
        return None
    return [top[i] for i in order]


# --- entry point -----------------------------------------------------------------------------


async def recommend(
    db: AsyncSession,
    settings: Settings,
    req: RecommendIn,
    viewer: Viewer,
    *,
    gateway: Any | None = None,
) -> Recommendation:
    from sqlalchemy import select

    from app.models.music import MusicTrack
    from app.music import library

    stmt = (
        select(MusicTrack)
        .where(MusicTrack.status == "ready", library.visible_clause(viewer))
        .order_by(MusicTrack.id)
    )
    tracks = list((await db.scalars(stmt)).all())
    svc = library.LibraryService(db, settings)
    recent: set[uuid.UUID] = set()
    if req.exclude_recent and viewer.client_id is not None:
        recent = await svc.recent_track_ids(viewer.client_id, settings.MUSIC_RECENT_USE_DAYS)
    summary = await svc.usage_summary([t.id for t in tracks], viewer.client_id)
    counts = {k: v[0] for k, v in summary.items()}
    previously = set(req.previously_used or [])
    excluded_recent = sum(
        1 for t in tracks if req.exclude_recent and t.id in recent and t.id not in previously
    )

    scored = score(tracks, req, recent=recent, usage_counts=counts, client_slug=viewer.client_slug)
    strategy = "deterministic"
    if req.use_ai and settings.MUSIC_RECOMMEND_AI and gateway is not None and scored:
        head = scored[:AI_RERANK_TOP]
        try:
            reranked = await _ai_rerank(settings, gateway, req, head)
        except Exception:  # budget, network, refusal, parse: keep the deterministic order
            reranked = None
        if reranked is not None:
            scored = reranked + scored[AI_RERANK_TOP:]
            strategy = "deterministic+ai"
    weights, moods, _ = infer(req)
    return Recommendation(
        items=scored[: req.limit],
        inferred_categories=[c for c, w in weights.items() if w >= 0.25],
        inferred_moods=moods,
        strategy=strategy,
        excluded_recent=excluded_recent,
    )


__all__ = [
    "LEXICON",
    "Recommendation",
    "Scored",
    "exclusion",
    "infer",
    "recommend",
    "score",
    "tokens",
]
