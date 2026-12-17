"""Aureon Music: licensed music library, recommendations and CPU rendering (docs/46-music.md).

Module ownership (each file has one job; see app/music/contracts.py for the shared shapes):

    scopes.py     API-key scopes and the categories/providers vocabulary
    storage.py    every path under DATA_ROOT/music, built from hashes and UUIDs only
    auth.py       API keys (hashed), principals, rate limiting, failed-auth limiting
    media.py      sandboxed FFmpeg/FFprobe execution, probing, file validation
    fetch.py      SSRF-safe HTTPS download and upload (host allowlists)
    providers.py  provider registry (Pixabay, Mixkit, manual, future) and licence checks
    library.py    tracks: ingest + SHA-256 dedup, list/filter/paginate, update, archive, usage
    streaming.py  HTTP Range responses for previews
    analysis.py   BPM, energy, loudness, waveform, segment selection, category inference
    recommend.py  deterministic recommendations (optional Claude re-ranking)
    render.py     render planning (FFmpeg argv), execution, FFprobe output validation
    jobs.py       render job queue: enqueue with idempotency, cancel, status, signed URLs
    cleanup.py    temporary/expired cleanup and storage capacity monitoring
"""
