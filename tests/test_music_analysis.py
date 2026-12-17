"""Audio analysis on synthesized signals (numpy only; one test decodes an FFmpeg wav).

BPM rule: click tracks between 72 and 170 BPM must read within +-3 BPM of the true tempo
(no octave errors allowed in that band; faster material may read at half time by design).
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.music import analysis
from app.music.analysis import analyze_pcm, best_segment, estimate_bpm, waveform_peaks
from app.music.contracts import SEGMENT_SECONDS, WAVEFORM_POINTS

SR = 22050


def click_track(bpm: float, seconds: float = 30.0, amp: float = 0.8) -> np.ndarray:
    rng = np.random.default_rng(7)
    x = np.zeros(int(SR * seconds), np.float32)
    n = int(0.015 * SR)
    burst = (rng.standard_normal(n) * np.exp(-np.linspace(0, 8, n))).astype(np.float32) * amp
    t = 0.0
    while t < seconds:
        i = round(t * SR)
        m = min(n, len(x) - i)
        if m > 0:
            x[i : i + m] += burst[:m]
        t += 60.0 / bpm
    return x


def pad(seconds: float = 20.0, gain: float = 0.03) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    tone = sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((220, 330, 440, 660), 1))
    return (gain * tone * (1 + 0.2 * np.sin(2 * np.pi * 0.1 * t))).astype(np.float32)


@pytest.mark.parametrize("bpm", [90, 120, 140])
def test_click_track_tempo(bpm: int) -> None:
    est = estimate_bpm(click_track(bpm), SR)
    assert est is not None
    assert abs(est - bpm) <= 3, est


def test_analyze_reports_tempo_and_bounds() -> None:
    r = analyze_pcm(click_track(120), SR)
    assert r.bpm is not None and abs(r.bpm - 120) <= 3
    assert r.duration_ms == 30_000
    assert 0.0 <= r.energy <= 1.0
    assert r.loudness_db < 0


def test_silence() -> None:
    r = analyze_pcm(np.zeros(SR * 20, np.float32), SR)
    assert r.bpm is None
    assert r.energy < 0.05
    assert r.loudness_db == -90.0
    assert r.waveform == [0.0] * WAVEFORM_POINTS


def test_pure_tone_has_no_tempo() -> None:
    t = np.arange(SR * 20) / SR
    assert estimate_bpm((0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), SR) is None


def test_energy_ordering() -> None:
    rng = np.random.default_rng(1)
    noise = np.clip(0.5 * rng.standard_normal(SR * 20), -1, 1).astype(np.float32)
    quiet_pad = analyze_pcm(pad(gain=0.03), SR).energy
    loud_pad = analyze_pcm(pad(gain=0.25), SR).energy
    driving = analyze_pcm(np.clip(click_track(124, 20) + pad(gain=0.12), -1, 1), SR).energy
    assert analyze_pcm(noise, SR).energy > quiet_pad
    # A loud but static pad scores below a driving rhythmic track.
    assert loud_pad < driving
    assert quiet_pad < loud_pad


def test_waveform_peaks() -> None:
    x = click_track(100, 10) * 0.5
    w = waveform_peaks(x)
    assert len(w) == WAVEFORM_POINTS
    assert max(w) == 1.0 and min(w) >= 0.0
    assert all(round(v, 3) == v for v in w)
    assert len(waveform_peaks(np.ones(50, np.float32), 200)) == 200
    assert waveform_peaks(np.zeros(0, np.float32)) == [0.0] * WAVEFORM_POINTS


def _check_segments(segs: list[dict[str, Any]], total_ms: int) -> None:
    scores = [s["score"] for s in segs]
    assert scores == sorted(scores, reverse=True)
    for s in segs:
        assert 0 <= s["start_ms"] < s["end_ms"] <= total_ms
        assert s["end_ms"] - s["start_ms"] == s["duration_ms"]
        assert 0.0 <= s["score"] <= 1.0
        assert s["label"] in {"intro", "build", "peak", "outro", "steady", "full"}
    by_len: dict[int, list[dict[str, Any]]] = {}
    for s in segs:
        if s["label"] != "full":
            by_len.setdefault(s["duration_ms"], []).append(s)
    for group in by_len.values():
        assert 1 <= len(group) <= 2
        if len(group) == 2:
            a, b = sorted(group, key=lambda s: s["start_ms"])
            assert a["end_ms"] <= b["start_ms"]


def test_segments_bounds_and_lengths() -> None:
    # quiet intro, loud body, fade out
    body = click_track(120, 70) + pad(70, 0.1)
    env = np.ones(len(body), np.float32)
    env[: 5 * SR] = np.linspace(0.02, 1, 5 * SR)
    env[-8 * SR :] = np.linspace(1, 0.0, 8 * SR)
    x = np.clip(body * env, -1, 1)
    r = analyze_pcm(x, SR)
    _check_segments(r.segments, r.duration_ms)
    lengths = {s["duration_ms"] for s in r.segments}
    assert lengths == {s * 1000 for s in SEGMENT_SECONDS}  # 70 s: no "full" segment
    best10 = next(s for s in r.segments if s["duration_ms"] == 10_000)
    assert best10["start_ms"] >= 3_000  # not in the faded-in intro
    assert best10["end_ms"] <= r.duration_ms - 4_000  # not in the fade out


def test_short_track_has_full_segment() -> None:
    r = analyze_pcm(click_track(110, 12), SR)
    _check_segments(r.segments, r.duration_ms)
    assert any(s["label"] == "full" and s["duration_ms"] == 12_000 for s in r.segments)
    assert {s["duration_ms"] for s in r.segments if s["label"] != "full"} == {10_000}
    tiny = analyze_pcm(click_track(110, 4), SR)
    assert [s["label"] for s in tiny.segments] == ["full"]


def test_best_segment_edge_cases() -> None:
    segs = [
        {
            "start_ms": 20_000,
            "end_ms": 50_000,
            "duration_ms": 30_000,
            "score": 0.9,
            "label": "peak",
        },
        {
            "start_ms": 5_000,
            "end_ms": 20_000,
            "duration_ms": 15_000,
            "score": 0.8,
            "label": "build",
        },
        {
            "start_ms": 52_000,
            "end_ms": 62_000,
            "duration_ms": 10_000,
            "score": 0.7,
            "label": "outro",
        },
    ]
    # exact length
    assert best_segment(segs, 15_000, 62_000)["start_ms"] == 5_000
    # 12 s: closest stored >= target is the 15 s one, cut to 12 s from its start
    s = best_segment(segs, 12_000, 62_000)
    assert (s["start_ms"], s["duration_ms"], s["label"]) == (5_000, 12_000, "build")
    # 10 s segment at the very end stays inside the track
    s = best_segment(segs, 10_000, 62_000)
    assert s["end_ms"] <= 62_000 and s["duration_ms"] == 10_000
    # longer than any stored segment: from the best one's start, shifted to fit
    s = best_segment(segs, 45_000, 62_000)
    assert s["duration_ms"] == 45_000 and s["end_ms"] <= 62_000 and s["start_ms"] == 17_000
    # track shorter than the target: whole track from 0
    assert best_segment(segs, 90_000, 62_000) == {
        "start_ms": 0,
        "end_ms": 62_000,
        "duration_ms": 62_000,
        "score": 0.0,
        "label": "full",
    }
    # no segments
    s = best_segment([], 10_000, 40_000)
    assert (s["start_ms"], s["end_ms"], s["label"]) == (0, 10_000, "full")
    # garbage entries are ignored
    s = best_segment([{"start_ms": "x"}, {}], 10_000, 40_000)
    assert s["start_ms"] == 0


def test_suggestions_use_fixed_vocabulary() -> None:
    from app.music.scopes import CATEGORIES

    for x in (pad(20, 0.03), np.clip(click_track(124, 20) + pad(20, 0.12), -1, 1)):
        r = analyze_pcm(x, SR)
        assert set(r.suggested_categories) <= set(CATEGORIES)
        assert set(r.suggested_moods) <= set(analysis.MOODS)
    calm = analyze_pcm(pad(20, 0.03), SR)
    assert "ambient" in calm.suggested_categories and "calm" in calm.suggested_moods


def _ffmpeg(*args: str) -> bytes:
    """Run ffmpeg with a fixed argv (no shell); return stdout."""
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", *args], check=True, capture_output=True
    ).stdout


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_analyze_file_with_ffmpeg_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav = tmp_path / "beat.wav"
    src = "sine=frequency=880:duration=12:beep_factor=8,volume=0.5"
    await asyncio.to_thread(_ffmpeg, "-f", "lavfi", "-i", src, "-ac", "1", "-ar", "44100", str(wav))

    async def decode(
        settings: Any, path: Path, sample_rate: int = 22050, max_seconds: Any = None
    ) -> np.ndarray:
        raw = await asyncio.to_thread(
            _ffmpeg, "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", str(sample_rate), "pipe:1"
        )
        return np.frombuffer(raw, dtype="<f4").astype(np.float32)

    # Use our own decoder so the test does not depend on media.py's sandboxing details.
    try:
        from app.music import media
    except ImportError:  # media.py not there yet: provide the contract function
        import sys
        import types

        import app.music as pkg

        media = types.ModuleType("app.music.media")
        monkeypatch.setitem(sys.modules, "app.music.media", media)
        monkeypatch.setattr(pkg, "media", media, raising=False)
    monkeypatch.setattr(media, "decode_pcm", decode, raising=False)

    r = await analysis.analyze_file(object(), wav)
    assert abs(r.duration_ms - 12_000) <= 50
    assert len(r.waveform) == WAVEFORM_POINTS
    assert r.loudness_db > -40
    _check_segments(r.segments, r.duration_ms)
