"""Shared types of the music modules, and the function signatures each module exposes.

The data types below are imported by several modules; they live here so no module depends on
another module's internals. The SIGNATURES section is the contract each module implements
exactly (names, parameters, return types, errors). Change it only together with every user.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

# --- errors --------------------------------------------------------------------------------


class MusicError(Exception):
    """A refusal with a stable machine code. Routes map it to
    HTTP `status` with body {"detail": {"code": code, "message": message}}."""

    status: int = 400

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        if status is not None:
            self.status = status


class MediaError(MusicError):
    """A file failed validation or a media tool failed. `retryable` for transient failures."""

    status = 422

    def __init__(
        self, code: str, message: str, status: int | None = None, *, retryable: bool = False
    ) -> None:
        super().__init__(code, message, status)
        self.retryable = retryable


class FetchError(MusicError):
    """A URL was refused (SSRF guard, host allowlist, size) or the transfer failed."""

    status = 422

    def __init__(
        self, code: str, message: str, status: int | None = None, *, retryable: bool = False
    ) -> None:
        super().__init__(code, message, status)
        self.retryable = retryable


class RenderError(MusicError):
    status = 422

    def __init__(
        self, code: str, message: str, status: int | None = None, *, retryable: bool = False
    ) -> None:
        super().__init__(code, message, status)
        self.retryable = retryable


# --- media ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StreamInfo:
    index: int
    codec_type: str  # "audio" | "video" | "data" | "subtitle" | "attachment"
    codec_name: str
    profile: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    pix_fmt: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    bit_rate: int | None = None  # bits per second
    duration_s: float | None = None
    attached_pic: bool = False  # cover art inside an audio file


@dataclass(frozen=True, slots=True)
class MediaProbe:
    format_name: str  # FFprobe's format_name, e.g. "mov,mp4,m4a,3gp,3g2,mj2", "mp3", "wav"
    duration_s: float
    size_bytes: int
    bit_rate: int | None
    streams: tuple[StreamInfo, ...]
    # True when the MP4 "moov" atom comes before "mdat" (fast start), for MP4 outputs.
    faststart: bool = False

    @property
    def audio(self) -> StreamInfo | None:
        return next((s for s in self.streams if s.codec_type == "audio"), None)

    @property
    def video(self) -> StreamInfo | None:
        return next(
            (s for s in self.streams if s.codec_type == "video" and not s.attached_pic), None
        )


@dataclass(frozen=True, slots=True)
class AudioFileInfo:
    audio_format: str  # one of scopes.AUDIO_FORMATS
    codec: str
    duration_s: float
    bitrate_kbps: int | None
    sample_rate: int
    channels: int


@dataclass(frozen=True, slots=True)
class ToolResult:
    returncode: int
    stderr_tail: str  # last ~4 KB, for diagnostics (never contains secrets: argv only)
    elapsed_s: float


# --- analysis ------------------------------------------------------------------------------


@dataclass(slots=True)
class AnalysisResult:
    duration_ms: int
    bpm: float | None
    energy: float  # 0..1, mean loudness normalised (see analysis.py)
    loudness_db: float  # mean RMS in dBFS
    waveform: list[float]  # WAVEFORM_POINTS peaks, 0..1
    # [{start_ms, end_ms, duration_ms, score, label}], best first per duration
    segments: list[dict[str, Any]]
    suggested_categories: list[str]
    suggested_moods: list[str]
    features: dict[str, Any] = field(default_factory=dict)


WAVEFORM_POINTS = 200
# Segment lengths (seconds) computed for every track: social Reels, Stories, longer edits.
SEGMENT_SECONDS: tuple[int, ...] = (10, 15, 30, 60)


# --- callers -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Viewer:
    """Who is asking, as the library and job services see it."""

    client_id: uuid.UUID | None  # None only for a signed-in Aureon admin session
    client_slug: str | None
    scopes: frozenset[str]
    user_id: uuid.UUID | None = None  # set for admin sessions

    @property
    def is_admin(self) -> bool:
        return "music:admin" in self.scopes

    def has(self, scope: str) -> bool:
        return scope in self.scopes or self.is_admin


# --- SIGNATURES (the contract between modules) -----------------------------------------------
#
# app/music/media.py
#   async def run_tool(settings, argv: list[str], *, cwd: Path, timeout_s: float,
#                      on_progress: Callable[[dict[str, str]], None] | None = None,
#                      cancel: asyncio.Event | None = None) -> ToolResult
#       argv[0] is settings.MUSIC_FFMPEG_PATH or MUSIC_FFPROBE_PATH; never a shell. Minimal env,
#       rlimits (address space MUSIC_FFMPEG_MEMORY_MB, CPU time, file size, no core dumps),
#       new session, killed (process group) on timeout/cancel.
#       Raises MediaError("tool_timeout", retryable=True) / MediaError("cancelled") /
#       MediaError("tool_failed") on non-zero exit.
#       on_progress receives the parsed key=value blocks of `-progress pipe:1`.
#   async def probe(settings, path: Path) -> MediaProbe   # MediaError("probe_failed")
#   def sniff(head: bytes) -> str | None   # magic bytes -> "mp3"|"wav"|"flac"|"ogg"|"m4a"|
#                                            "mp4"|"mov"|"webm"|"png"|"jpeg"|"webp"|None
#   async def validate_audio(settings, path: Path) -> AudioFileInfo
#       magic bytes + FFprobe: one audio stream (cover art allowed), allowed format,
#       MUSIC_MIN/MAX_TRACK_SECONDS, sane sample rate/channels. MediaError("invalid_audio", ...)
#   async def validate_image(settings, path: Path) -> MediaProbe   # png/jpeg/webp, <= 8192 px
#   async def validate_video(settings, path: Path) -> MediaProbe   # mp4/mov/webm, has video,
#                                                                    # <= 4096 px, <= 600 s
#   async def decode_pcm(settings, path: Path, sample_rate: int = 22050,
#                        max_seconds: float | None = None) -> numpy.ndarray  # mono float32 -1..1
#   async def make_preview(settings, src: Path, dest: Path) -> None   # MP3 96 kbps 44.1 kHz
#
# app/music/fetch.py
#   async def download(url: str, dest: Path, *, allowed_hosts: Sequence[str], max_bytes: int,
#                      timeout_s: float = 60.0) -> int        # bytes written
#   async def upload_put(url: str, src: Path, *, allowed_hosts: Sequence[str],
#                        content_type: str, timeout_s: float = 120.0) -> int  # HTTP status
#   def check_url(url: str, allowed_hosts: Sequence[str]) -> str   # returns host; FetchError
#       https only, no credentials, port 443 only, host in allowlist (exact match, or a
#       "*.example.com" entry), DNS answers all public (no private/loopback/link-local/
#       reserved/multicast, IPv4 and IPv6), connect to the resolved IP, no redirects.
#
# app/music/cleanup.py
#   def disk_report(settings) -> dict[str, Any]
#       {total_bytes, free_bytes, used_bytes, library_bytes, previews_bytes, renders_bytes,
#        staging_bytes, inbox_bytes, min_free_bytes, render_cap_bytes, ok}
#   def write_refusal(settings, *, for_render: bool) -> str | None   # reason or None
#   async def cleanup_once(settings, maker, now: datetime | None = None) -> dict[str, int]
#       expires finished render outputs past expires_at (status -> "expired", files removed),
#       removes staging files older than 1 h, removes render dirs with no active job, deletes
#       finished job rows older than MUSIC_JOB_RETENTION_DAYS. NEVER touches library/previews.
#
# app/music/providers.py
#   @dataclass ProviderSpec(id, label, licence_name, licence_url, api_download: bool,
#                           import_hosts: tuple[str, ...], requires_rights_confirmation: bool,
#                           notes: str)
#   PROVIDERS: Mapping[str, ProviderSpec]
#   def get_provider(provider_id: str) -> ProviderSpec          # MusicError("unknown_provider")
#   def licence_problems(track: MusicTrack, now: datetime | None = None) -> list[str]
#   def eligible_for_commercial_use(track: MusicTrack, now: datetime | None = None) -> bool
#   def validate_metadata(meta: TrackMetadataIn) -> list[str]   # problems that refuse an ingest
#
# app/music/library.py
#   class LibraryService(db: AsyncSession, settings: Settings):
#     async def stage_upload(self, upload: UploadFile) -> tuple[Path, str, int]  # path, sha, size
#     async def stage_inbox(self, name: str) -> tuple[Path, str, int]          # copies to staging
#     async def stage_url(self, url: str) -> tuple[Path, str, int]             # fetch.download
#     async def ingest(self, staged: Path, sha256: str, size: int, meta: TrackMetadataIn,
#                      viewer: Viewer) -> tuple[MusicTrack, bool]
#         dedup by SHA-256 (returns the existing track, created=False, staged file removed);
#         else moves the file to storage.master_relpath(sha, sniffed format), status "pending"
#         (the worker validates with FFprobe, analyses, makes the preview, then "ready").
#     async def list(self, filters: TrackFilters, viewer: Viewer) -> tuple[list[MusicTrack], int]
#     async def get(self, track_id: uuid.UUID, viewer: Viewer) -> MusicTrack | None
#     async def update(self, track: MusicTrack, patch: TrackUpdateIn, viewer: Viewer) -> MusicTrack
#     async def archive(self, track: MusicTrack, viewer: Viewer, *, purge: bool = False) -> None
#     async def record_usage(self, track_id, client_id, context: str, *, job_id=None,
#                            external_ref: str | None = None) -> None
#     async def usage_summary(self, track_ids, client_id=None)
#         -> dict[uuid, tuple[int, datetime | None]]
#     async def recent_track_ids(self, client_id: uuid.UUID, days: int) -> set[uuid.UUID]
#     async def category_counts(self, viewer: Viewer) -> dict[str, int]
#     async def stats(self, viewer: Viewer) -> dict[str, Any]          # tracks + usage parts
#   def visible_clause(viewer)  # SQLAlchemy filter: shared, or private owned by viewer (admin: all)
#   def track_out(settings, track, viewer, *, with_waveform=False,
#                 usage: tuple[int, datetime | None] | None = None) -> TrackOut
#
# app/music/streaming.py
#   def range_response(path: Path, range_header: str | None, media_type: str,
#                      headers: dict[str, str] | None = None) -> Response   # 200 / 206 / 416
#
# app/music/analysis.py
#   def analyze_pcm(samples: numpy.ndarray, sample_rate: int) -> AnalysisResult
#   def estimate_bpm(samples, sample_rate) -> float | None
#   def waveform_peaks(samples, points: int = WAVEFORM_POINTS) -> list[float]
#   def best_segment(segments: list[dict], target_ms: int, total_ms: int) -> dict
#       the stored segment closest in length to target_ms, else a window cut from the best
#       one, else {"start_ms": 0, ...,"label": "full"}; never beyond total_ms.
#   async def analyze_file(settings, path: Path) -> AnalysisResult  # uses media.decode_pcm
#
# app/music/recommend.py
#   @dataclass Scored(track: MusicTrack, score: float, reasons: list[str], segment: dict)
#   @dataclass Recommendation(items: list[Scored], inferred_categories: list[str],
#                             inferred_moods: list[str], strategy: str, excluded_recent: int)
#   def infer(req: RecommendIn) -> tuple[dict[str, float], list[str], float | None]
#       category weights, moods, target energy (None = no preference)
#   def score(tracks, req: RecommendIn, *, recent: set[uuid.UUID],
#             usage_counts: dict[uuid.UUID, int], client_slug: str | None) -> list[Scored]
#   async def recommend(db, settings, req: RecommendIn, viewer: Viewer, *,
#                       gateway: Any | None = None) -> Recommendation
#
# app/music/render.py
#   @dataclass RenderPlan(argv: list[str], output: Path, work_dir: Path, duration_s: float)
#   def build_plan(settings, spec: RenderIn, *, work_dir: Path, inputs: list[Path],
#                  music: Path | None, music_start_s: float, music_duration_s: float | None,
#                  source_has_audio: bool = False) -> RenderPlan
#   def validate_output(probe: MediaProbe, spec: RenderIn) -> list[str]   # [] = valid
#   async def execute(settings, plan: RenderPlan, *, on_progress: Callable[[int], None],
#                     cancel: asyncio.Event, timeout_s: float | None = None) -> None
#       RenderError; timeout_s defaults to MUSIC_RENDER_TIMEOUT_SECONDS (the job's own value)
#
# app/music/jobs.py
#   async def submit(db, settings, viewer: Viewer, body: RenderIn) -> tuple[MusicRenderJob, bool]
#   async def get_job(db, viewer: Viewer, job_id: uuid.UUID) -> MusicRenderJob | None
#   async def cancel_or_remove(db, settings, job: MusicRenderJob) -> MusicRenderJob
#   def job_out(settings, job: MusicRenderJob) -> JobOut
#   def sign(settings, job_id: uuid.UUID, exp: int) -> str
#   def verify(settings, job_id: uuid.UUID, exp: int, sig: str, now: float | None = None) -> bool
#   async def wake(redis, settings) -> None
#   async def render_stats(db, viewer: Viewer) -> dict[str, Any]
#
# app/music/auth.py
#   KEY_PREFIX = "amk_"
#   def generate_key() -> tuple[str, str, str]          # (full key, prefix, sha256 hex)
#   async def music_key(request, settings) -> Viewer    # the route dependency (name is pinned
#       by tests/test_route_auth.py): Authorization: Bearer amk_..., or an Aureon orchestrator
#       token (aud "aureon") carrying music:* scopes. 401 / 403 / 429 / 503.
#   def require(scope: str) -> Callable[..., Viewer]     # Depends(require("music:read"))
