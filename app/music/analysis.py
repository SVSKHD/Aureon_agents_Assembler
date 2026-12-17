"""Audio analysis of library tracks: loudness, energy, tempo, waveform, usable segments.

numpy only (no scipy/librosa). Everything works on mono float PCM in -1..1 and is
deterministic: the same samples always give the same result. Category and mood suggestions
made here are hints stored in `track.analysis`; categories an administrator gives always win.

Safety: analysis never touches the filesystem except through `media.decode_pcm` (FFmpeg with
an argv list, resource limits, at most 15 minutes decoded), and every array is processed in
bounded blocks so a long track cannot allocate an STFT of the whole file at once.

Formulas (documented because other modules and admins read these numbers):

- loudness_db: 20*log10(mean frame RMS) over 2048-sample frames, 512 hop; floor -90 dBFS.
- energy (0..1) = 0.6 * loud + 0.4 * activity, where
    loud     = clip((loudness_db + 40) / 32, 0, 1)        (-40 dBFS -> 0, -8 dBFS -> 1)
    activity = 0.5 * flux_score + 0.5 * density_score
    flux_score    = 1 - exp(-mean_band_flux / 0.6)        (how much the spectrum moves)
    density_score = clip(onsets_per_second / 3, 0, 1)     (strong onsets per second)
  So a loud but static pad tops out near 0.6 while a loud, driving track approaches 1.
- bpm: onset-strength envelope = half-wave rectified spectral flux of log-compressed band
  magnitudes (STFT n_fft 2048, hop 256, hann, 24 log-spaced bands; the reference frame is the
  max of the previous 3 frames and neighbouring bands, SuperFlux style), local-mean removed.
  Unbiased autocorrelation; each tempo 60..200 BPM is scored ac(L) + 0.5*ac(2L) and weighted
  by a log-normal prior centred on 110 BPM (sigma 0.9 octave), so of two octave-equivalent
  tempi the one nearer 110 wins (a 140 BPM click track reads 140, not 70). The lag is then
  refined on a multiple of the period (sub-frame accuracy). Octave correction: a result
  under 72 BPM is doubled when the half lag is at least 0.6 as strong; a result over 170 is
  halved when the double lag is at least 0.9 as strong (so very fast material, e.g. 174 BPM
  drum and bass, reads at half time: 87). None when the envelope is too weak or not
  periodic (silence, a pure tone, a static pad, plain noise).
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt

from app.music.contracts import SEGMENT_SECONDS, WAVEFORM_POINTS, AnalysisResult
from app.music.scopes import CATEGORIES

FloatArray = npt.NDArray[np.float64]

ANALYSIS_SAMPLE_RATE = 22050
MAX_ANALYSIS_SECONDS = 15 * 60
FRAME = 2048
HOP = 512
ONSET_NFFT = 2048
ONSET_HOP = 256
N_BANDS = 24
LOUDNESS_FLOOR_DB = -90.0
MIN_BPM = 60.0
MAX_BPM = 200.0
PRIOR_BPM = 110.0
PRIOR_SIGMA_OCT = 0.9
FULL_SEGMENT_MAX_MS = 60_000
_FLUX_LAG = 3  # onset frames in the flux reference
_BLOCK = 2048  # frames per STFT block (bounded memory)
_EPS = 1e-12

MOODS: tuple[str, ...] = (
    "calm",
    "uplifting",
    "energetic",
    "elegant",
    "dreamy",
    "inspiring",
    "playful",
    "serious",
)


# --- basic signal helpers ------------------------------------------------------------------


def _mono(samples: npt.NDArray[Any]) -> npt.NDArray[np.float32]:
    x = np.asarray(samples)
    if x.ndim == 2:
        # (n, channels) or (channels, n): the channel axis is the short one.
        axis = 1 if x.shape[0] >= x.shape[1] else 0
        x = x.mean(axis=axis)
    x = np.nan_to_num(x.astype(np.float32, copy=False).ravel(), nan=0.0, posinf=0.0, neginf=0.0)
    return np.clip(x, -1.0, 1.0)


def _frame_rms(x: npt.NDArray[np.float32], frame: int = FRAME, hop: int = HOP) -> FloatArray:
    """RMS per frame (frames start every `hop` samples; the last frame is zero padded)."""
    n = len(x)
    if n == 0:
        return np.zeros(1)
    n_frames = 1 + max(0, math.ceil((n - frame) / hop))
    out = np.empty(n_frames)
    for b0 in range(0, n_frames, _BLOCK):
        b1 = min(n_frames, b0 + _BLOCK)
        seg = x[b0 * hop : (b1 - 1) * hop + frame].astype(np.float64)
        need = (b1 - 1 - b0) * hop + frame
        if len(seg) < need:
            seg = np.pad(seg, (0, need - len(seg)))
        sq = np.concatenate(([0.0], np.cumsum(seg * seg)))
        starts = np.arange(b1 - b0) * hop
        out[b0:b1] = np.sqrt(np.maximum(sq[starts + frame] - sq[starts], 0.0) / frame)
    return out


def _db(v: FloatArray | float) -> Any:
    return np.maximum(20.0 * np.log10(np.maximum(v, _EPS)), LOUDNESS_FLOOR_DB)


def _band_matrix(sr: int, n_fft: int) -> FloatArray:
    """(bins x bands) 0/1 matrix of log-spaced bands from 60 Hz to Nyquist."""
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    edges = np.geomspace(60.0, sr / 2.0, N_BANDS + 1)
    m = np.zeros((len(freqs), N_BANDS))
    for b in range(N_BANDS):
        sel = (freqs >= edges[b]) & (freqs < edges[b + 1])
        if not sel.any():  # very narrow low bands: take the nearest bin
            sel = np.zeros(len(freqs), dtype=bool)
            sel[int(np.argmin(np.abs(freqs - edges[b])))] = True
        m[sel, b] = 1.0
    return m


def _onset_features(x: npt.NDArray[np.float32], sr: int) -> tuple[FloatArray, float]:
    """Half-wave rectified band flux per onset frame, and the energy-weighted mean spectral
    centroid in Hz (brightness)."""
    n = len(x)
    if n < ONSET_NFFT:
        x = np.pad(x, (0, ONSET_NFFT - n))
        n = ONSET_NFFT
    n_frames = 1 + (n - ONSET_NFFT) // ONSET_HOP
    win = np.hanning(ONSET_NFFT)
    scale = 2.0 / win.sum()  # a full-scale sine peaks at ~1.0
    bands = _band_matrix(sr, ONSET_NFFT)
    freqs = np.fft.rfftfreq(ONSET_NFFT, 1.0 / sr)
    logbands = np.empty((n_frames, N_BANDS))
    cen_num = 0.0
    cen_den = 0.0
    idx = np.arange(ONSET_NFFT)
    for b0 in range(0, n_frames, _BLOCK):
        b1 = min(n_frames, b0 + _BLOCK)
        starts = np.arange(b0, b1) * ONSET_HOP
        frames = x[starts[:, None] + idx[None, :]].astype(np.float64) * win
        mag = np.abs(np.fft.rfft(frames, axis=1)) * scale
        logbands[b0:b1] = np.log1p(100.0 * (mag @ bands))
        tot = mag.sum(axis=1)
        cen_num += float((mag @ freqs).sum())
        cen_den += float(tot.sum())
    # SuperFlux-style reference: the maximum of the previous few frames and neighbouring
    # bands, so steady tones, vibrato and fast beating between partials are not onsets.
    ref = logbands.copy()
    ref[:, 1:] = np.maximum(ref[:, 1:], logbands[:, :-1])
    ref[:, :-1] = np.maximum(ref[:, :-1], logbands[:, 1:])
    prev = np.zeros_like(ref)
    for lag in range(1, _FLUX_LAG + 1):
        prev[lag:] = np.maximum(prev[lag:], ref[:-lag])
    flux = np.maximum(logbands - prev, 0.0).sum(axis=1)
    flux[:_FLUX_LAG] = 0.0
    centroid = cen_num / cen_den if cen_den > _EPS else 0.0
    return flux, centroid


def _smooth(v: FloatArray, width: int) -> FloatArray:
    if width <= 1 or len(v) < width:
        return v
    k = np.hanning(width + 2)[1:-1]
    k /= k.sum()
    return np.convolve(v, k, mode="same")


def _onset_envelope(flux: FloatArray, fps: float) -> FloatArray:
    """Flux minus its local mean (~1 s), rectified: what remains are the onsets."""
    w = max(3, int(fps))
    local = np.convolve(flux, np.ones(w) / w, mode="same")
    return np.maximum(flux - local, 0.0)


def _strong_onsets(env: FloatArray, fps: float) -> FloatArray:
    """Times (s) of local maxima above mean + 1.5 std, at least 100 ms apart."""
    if len(env) < 3 or float(env.std()) <= _EPS:
        return np.zeros(0)
    thr = float(env.mean() + 1.5 * env.std())
    mid = env[1:-1]
    peaks = np.nonzero((mid > env[:-2]) & (mid >= env[2:]) & (mid > thr))[0] + 1
    out: list[float] = []
    gap = 0.1
    for p in peaks:
        t = p / fps
        if not out or t - out[-1] >= gap:
            out.append(t)
    return np.asarray(out)


# --- tempo ---------------------------------------------------------------------------------


def _autocorr(env: FloatArray) -> FloatArray:
    n = len(env)
    e = env - env.mean()
    size = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(e, size)
    ac = np.fft.irfft(spec * np.conj(spec), size)[:n]
    ac /= np.arange(n, 0, -1)  # unbiased: long lags are not penalised for having fewer terms
    if ac[0] <= _EPS:
        return np.zeros(n)
    out: FloatArray = ac / ac[0]
    return out


def _ac_at(ac: FloatArray, lag: float) -> float:
    if lag < 1 or lag >= len(ac) - 1:
        return 0.0
    return float(np.interp(lag, np.arange(len(ac)), ac))


def _refine_lag(ac: FloatArray, lag: float) -> float:
    """Sub-frame lag: parabolic peak near the largest strong multiple of the period."""
    base = _ac_at(ac, lag)
    for m in (4, 3, 2, 1):
        target = lag * m
        if target + 3 >= len(ac) // 2 and m > 1:
            continue
        lo = max(1, round(target) - 2)
        hi = min(len(ac) - 2, round(target) + 2)
        if hi <= lo:
            continue
        k = lo + int(np.argmax(ac[lo : hi + 1]))
        if m > 1 and ac[k] < 0.5 * base:
            continue
        a, b, c = ac[k - 1], ac[k], ac[k + 1]
        denom = a - 2 * b + c
        off = 0.5 * (a - c) / denom if abs(denom) > _EPS else 0.0
        return (k + float(np.clip(off, -0.5, 0.5))) / m
    return lag


def _tempo_from_envelope(env: FloatArray, fps: float) -> float | None:
    # Too short, or no onset clearly above the flux floor (silence, a steady tone or pad).
    if len(env) < int(fps * 4) or float(np.percentile(env, 99)) < 0.1:
        return None
    env = _smooth(env, 3)
    ac = _autocorr(env)
    bpms = np.arange(MIN_BPM, MAX_BPM + 0.25, 0.5)
    lags = 60.0 * fps / bpms
    grid = np.arange(len(ac))
    a1 = np.interp(lags, grid, ac, right=0.0)
    a2 = np.interp(2 * lags, grid, ac, right=0.0)
    raw = a1 + 0.5 * a2
    prior = np.exp(-0.5 * (np.log2(bpms / PRIOR_BPM) / PRIOR_SIGMA_OCT) ** 2)
    i = int(np.argmax(raw * prior))
    # Weak or aperiodic envelope (noise, a static tone): no tempo.
    if a1[i] < 0.2:
        return None
    lag = _refine_lag(ac, float(lags[i]))
    bpm = 60.0 * fps / lag
    if bpm < 72 and _ac_at(ac, lag / 2) >= 0.6 * _ac_at(ac, lag) and bpm * 2 <= MAX_BPM:
        bpm *= 2
    elif bpm > 170 and _ac_at(ac, lag * 2) >= 0.9 * _ac_at(ac, lag):
        bpm /= 2
    return round(float(bpm), 2)


def estimate_bpm(samples: npt.NDArray[Any], sample_rate: int) -> float | None:
    x = _mono(samples)
    if float(np.abs(x).max(initial=0.0)) < 1e-4:
        return None
    flux, _ = _onset_features(x, sample_rate)
    fps = sample_rate / ONSET_HOP
    return _tempo_from_envelope(_onset_envelope(flux, fps), fps)


# --- waveform ------------------------------------------------------------------------------


def waveform_peaks(samples: npt.NDArray[Any], points: int = WAVEFORM_POINTS) -> list[float]:
    x = np.abs(_mono(samples))
    n = len(x)
    if n == 0 or points <= 0:
        return [0.0] * max(points, 0)
    starts = np.minimum(np.linspace(0, n, points + 1)[:-1].astype(np.int64), n - 1)
    peaks = np.maximum.reduceat(x, starts).astype(np.float64)
    top = float(peaks.max())
    if top <= _EPS:
        return [0.0] * points
    return [round(float(v), 3) for v in np.clip(peaks / top, 0.0, 1.0)]


# --- segments ------------------------------------------------------------------------------


def _per_second(rms: FloatArray, sr: int, total_s: float) -> FloatArray:
    """Loudness per whole second, normalised 0..1 from -60..0 dBFS."""
    fps = sr / HOP
    n_sec = max(1, math.ceil(total_s))
    out = np.zeros(n_sec)
    for s in range(n_sec):
        a, b = int(s * fps), int((s + 1) * fps)
        chunk = rms[a : max(b, a + 1)]
        if len(chunk):
            out[s] = float(np.sqrt(np.mean(chunk * chunk)))
    return np.asarray(np.clip((_db(out) + 60.0) / 60.0, 0.0, 1.0))


def _label(pos: float, level: float, rising: float) -> str:
    if level >= 0.97 and 0.15 < pos < 0.85:
        return "peak"
    if pos < 0.25:
        return "intro"
    if pos > 0.8:
        return "outro"
    if rising > 0.06:
        return "build"
    return "steady"


def _segments(
    e: FloatArray, onsets: FloatArray, total_ms: int, lengths: tuple[int, ...] = SEGMENT_SECONDS
) -> list[dict[str, Any]]:
    """Best 1-2 non-overlapping windows per length. Window score (0..1):
    0.45*level (window mean loudness / best window's) + 0.25*stability (1 - std/0.15)
    + 0.15*(1 - drop) (mean minus the quietest second, /0.3) + 0.15*onset (start lands
    within 0.5 s of a strong onset), minus 0.3 when the window starts inside leading silence
    and up to 0.25 when it ends inside the closing fade (or its last 2 s sag below 70%)."""
    total_s = total_ms / 1000.0
    n = len(e)
    med = float(np.median(e)) if n else 0.0
    lead = 0
    while lead < n and e[lead] < 0.15:
        lead += 1
    fade_start = n
    while fade_start > 0 and e[fade_start - 1] < 0.8 * med:
        fade_start -= 1
    out: list[dict[str, Any]] = []
    for length in lengths:
        if length * 1000 > total_ms or length > n:
            continue
        starts = range(0, n - length + 1)
        means = np.array([e[s : s + length].mean() for s in starts])
        best_mean = float(means.max()) if len(means) else 0.0
        cands: list[tuple[float, int, int, float, float]] = []
        for s in starts:
            w = e[s : s + length]
            mean = float(means[s])
            level = mean / best_mean if best_mean > _EPS else 0.0
            stability = 1.0 - min(1.0, float(w.std()) / 0.15)
            drop = min(1.0, max(0.0, (mean - float(w.min())) / 0.3))
            start_ms = s * 1000
            onset = 0.0
            if len(onsets):
                j = int(np.argmin(np.abs(onsets - s)))
                if abs(float(onsets[j]) - s) <= 0.5:
                    onset = 1.0
                    start_ms = round(float(onsets[j]) * 1000)
            start_ms = max(0, min(start_ms, total_ms - length * 1000))
            penalty = 0.0
            if lead and s < lead:
                penalty += 0.3
            end = s + length
            if fade_start < n and end > fade_start:
                penalty += 0.25 * min(1.0, (end - fade_start) / length)
            elif length >= 4 and mean > _EPS and float(w[-2:].mean()) < 0.7 * mean:
                penalty += 0.15
            score = 0.45 * level + 0.25 * stability + 0.15 * (1 - drop) + 0.15 * onset - penalty
            half = length // 2
            rising = float(w[half:].mean() - w[:half].mean()) if half else 0.0
            cands.append((round(max(0.0, min(1.0, score)), 4), s, start_ms, level, rising))
        cands.sort(key=lambda c: (-c[0], c[1]))
        picked: list[tuple[float, int, int, float, float]] = []
        for c in cands:
            if len(picked) == 2:
                break
            if picked and c[0] < 0.5 * picked[0][0]:
                break
            lo, hi = c[2], c[2] + length * 1000
            if any(lo < p[2] + length * 1000 and p[2] < hi for p in picked):
                continue
            picked.append(c)
        for score, _s, start_ms, level, rising in picked:
            pos = (start_ms / 1000 + length / 2) / total_s if total_s > 0 else 0.0
            out.append(
                {
                    "start_ms": start_ms,
                    "end_ms": start_ms + length * 1000,
                    "duration_ms": length * 1000,
                    "score": score,
                    "label": _label(pos, level, rising),
                }
            )
    if 0 < total_ms <= FULL_SEGMENT_MAX_MS:
        full_score = round(float(np.clip(0.4 + 0.6 * (1.0 - min(1.0, e.std() / 0.25)), 0, 1)), 4)
        out.append(
            {
                "start_ms": 0,
                "end_ms": total_ms,
                "duration_ms": total_ms,
                "score": full_score if n and e.max() > 0 else 0.0,
                "label": "full",
            }
        )
    out.sort(key=lambda d: (-d["score"], d["duration_ms"], d["start_ms"]))
    return out


def best_segment(segments: list[dict[str, Any]], target_ms: int, total_ms: int) -> dict[str, Any]:
    """The window to use for an output of `target_ms`.

    - Track no longer than the target: the whole track from 0 (the renderer loops it).
    - Otherwise the stored segment closest in length that is >= target (ties: higher score,
      earlier start), cut to target_ms from its start, shifted left if needed to stay inside
      the track.
    - No stored segment long enough: target_ms cut from the best-scoring segment's start
      (shifted to fit); no segments at all: from 0, label "full".
    """
    target_ms = max(0, int(target_ms))
    total_ms = max(0, int(total_ms))
    if total_ms <= target_ms or target_ms == 0:
        length = total_ms if total_ms <= target_ms else target_ms
        return {
            "start_ms": 0,
            "end_ms": length,
            "duration_ms": length,
            "score": 0.0,
            "label": "full",
        }
    valid = [
        s
        for s in segments
        if isinstance(s, dict)
        and isinstance(s.get("start_ms"), int | float)
        and isinstance(s.get("duration_ms"), int | float)
        and s["duration_ms"] > 0
    ]
    longer = [s for s in valid if s["duration_ms"] >= target_ms]
    chosen: dict[str, Any] | None
    if longer:
        chosen = min(
            longer,
            key=lambda s: (s["duration_ms"], -float(s.get("score", 0.0)), s["start_ms"]),
        )
    elif valid:
        chosen = max(valid, key=lambda s: (float(s.get("score", 0.0)), -s["start_ms"]))
    else:
        chosen = None
    start = int(chosen["start_ms"]) if chosen else 0
    start = max(0, min(start, total_ms - target_ms))
    return {
        "start_ms": start,
        "end_ms": start + target_ms,
        "duration_ms": target_ms,
        "score": float(chosen.get("score", 0.0)) if chosen else 0.0,
        "label": str(chosen.get("label", "steady")) if chosen else "full",
    }


# --- suggestions ---------------------------------------------------------------------------


def suggest(features: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Category and mood hints (at most 3 each, strongest first) from bpm, energy,
    brightness (spectral centroid, Hz) and dynamics (RMS std, dB). Heuristics only."""
    bpm = features.get("bpm")
    energy = float(features.get("energy", 0.0))
    bright = float(features.get("brightness_hz", 0.0))
    dyn = float(features.get("dynamics_db", 0.0))
    rate = float(features.get("onset_rate", 0.0))
    has_beat = bpm is not None
    b = float(bpm) if bpm is not None else 0.0

    cats: dict[str, float] = {}
    if energy < 0.4 and rate < 1.5:
        cats["ambient"] = 1.0 - energy
    if 0.25 <= energy <= 0.6 and (not has_beat or 65 <= b <= 105):
        cats["chill"] = 0.7
    if dyn >= 6.0 and 0.3 <= energy <= 0.8:
        cats["cinematic"] = 0.6 + min(0.3, (dyn - 6.0) / 20)
    if energy >= 0.65 and has_beat and 108 <= b <= 145:
        cats["upbeat"] = 0.6 + energy * 0.3
    if energy >= 0.5 and has_beat and 90 <= b <= 130:
        cats["motivational"] = 0.55 + (0.1 if dyn >= 4 else 0.0)
    if 0.4 <= energy <= 0.7 and has_beat and 90 <= b <= 125 and bright < 3500:
        cats["corporate"] = 0.6
    if bright >= 2500 and has_beat:
        cats["technology"] = 0.5 + min(0.3, (bright - 2500) / 5000)
    if 0.2 <= energy <= 0.55 and (not has_beat or b < 100) and bright < 3000:
        cats["luxury"] = 0.55
    if 0.25 <= energy <= 0.6 and 1000 <= bright <= 2500 and 0.5 <= rate <= 3:
        cats["acoustic"] = 0.4

    moods: dict[str, float] = {}
    if energy < 0.35:
        moods["calm"] = 1.0 - energy
    if energy < 0.45 and rate < 1.0:
        moods["dreamy"] = 0.6
    if 0.25 <= energy <= 0.55 and bright < 3000:
        moods["elegant"] = 0.55
    if 0.5 <= energy <= 0.85 and has_beat and 95 <= b <= 135:
        moods["uplifting"] = 0.6
    if energy >= 0.7:
        moods["energetic"] = energy
    if dyn >= 5.0 and energy >= 0.4:
        moods["inspiring"] = 0.5
    if has_beat and b >= 112 and bright >= 2000 and 0.45 <= energy <= 0.85:
        moods["playful"] = 0.5
    if bright < 1200 and 0.3 <= energy <= 0.6:
        moods["serious"] = 0.45

    def top(d: dict[str, float]) -> list[str]:
        return [k for k, _ in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]

    return [c for c in top(cats) if c in CATEGORIES], top(moods)


# --- entry points --------------------------------------------------------------------------


def analyze_pcm(samples: npt.NDArray[Any], sample_rate: int) -> AnalysisResult:
    x = _mono(samples)
    sr = int(sample_rate)
    total_ms = round(len(x) * 1000 / sr) if sr > 0 else 0
    rms = _frame_rms(x)
    loudness = float(_db(float(rms.mean())))
    flux, centroid = _onset_features(x, sr)
    fps = sr / ONSET_HOP
    env = _onset_envelope(flux, fps)
    silent = float(np.abs(x).max(initial=0.0)) < 1e-4
    bpm = None if silent else _tempo_from_envelope(env, fps)
    onsets = np.zeros(0) if silent else _strong_onsets(env, fps)
    dur_s = max(total_ms / 1000.0, 1e-3)
    # Onsets only count when they rise clearly above the band noise floor.
    if len(onsets):
        onsets = onsets[env[np.clip((onsets * fps).astype(int), 0, len(env) - 1)] > 0.5]
    strong = onsets
    onset_rate = len(strong) / dur_s
    loud = float(np.clip((loudness + 40.0) / 32.0, 0.0, 1.0))
    flux_score = 1.0 - math.exp(-float(flux.mean()) / 0.6) if len(flux) else 0.0
    density_score = float(np.clip(onset_rate / 3.0, 0.0, 1.0))
    activity = 0.5 * flux_score + 0.5 * density_score
    energy = round(float(np.clip(0.6 * loud + 0.4 * activity, 0.0, 1.0)), 3)
    if silent:
        energy = 0.0
    active = rms[rms > 10 ** (-60 / 20)]
    dynamics = float(np.std(_db(active))) if len(active) > 1 else 0.0
    e = _per_second(rms, sr, total_ms / 1000.0)
    segments = _segments(e, strong, total_ms)
    features: dict[str, Any] = {
        "bpm": bpm,
        "energy": energy,
        "loudness_db": round(loudness, 2),
        "brightness_hz": round(centroid, 1),
        "dynamics_db": round(dynamics, 2),
        "onset_rate": round(onset_rate, 3),
        "loud_score": round(loud, 3),
        "activity": round(activity, 3),
        "flux_mean": round(float(flux.mean()), 4) if len(flux) else 0.0,
        "sample_rate": sr,
    }
    cats, moods = suggest(features)
    return AnalysisResult(
        duration_ms=total_ms,
        bpm=bpm,
        energy=energy,
        loudness_db=round(loudness, 2),
        waveform=waveform_peaks(x),
        segments=segments,
        suggested_categories=cats,
        suggested_moods=moods,
        features=features,
    )


async def analyze_file(settings: Any, path: Path) -> AnalysisResult:
    """Decode (FFmpeg, mono 22.05 kHz, at most 15 minutes) and analyse off the event loop."""
    from app.music import media  # written alongside; imported lazily

    pcm = await media.decode_pcm(
        settings, path, sample_rate=ANALYSIS_SAMPLE_RATE, max_seconds=MAX_ANALYSIS_SECONDS
    )
    return await asyncio.to_thread(analyze_pcm, pcm, ANALYSIS_SAMPLE_RATE)


__all__ = [
    "ANALYSIS_SAMPLE_RATE",
    "MOODS",
    "analyze_file",
    "analyze_pcm",
    "best_segment",
    "estimate_bpm",
    "suggest",
    "waveform_peaks",
]
