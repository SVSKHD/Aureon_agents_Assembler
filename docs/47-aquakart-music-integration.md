# 47 — Aquakart backend: using Aureon Music

For the Aquakart backend team. How the Aquakart backend lists and previews licensed music, asks for
recommendations, renders a short product video with music, and downloads it. The service itself is described in
docs/46-music.md; the machine-readable contract is `docs/openapi-music.json`; ready-made requests are in
`docs/music-examples.http`.

**Aquakart Backend and the Aquakart CRM were not modified.** Nothing here has been deployed into Aquakart; this is the
contract the Aquakart team implements against.

## 1. Connection

| Item | Value |
|---|---|
| Base URL | `https://api.spasta.online/api/v1/music` — **to be confirmed by the owner** before go-live |
| Auth | `Authorization: Bearer amk_…` (an Aquakart API key issued by an Aureon admin) |
| Cloudflare Access | While Cloudflare Access stays on for `/api/` on `api.spasta.online`, every request (signed downloads included) also needs the service-token headers `CF-Access-Client-Id` and `CF-Access-Client-Secret`. If the owner adds an Access bypass policy for `/api/v1/music/`, these become unnecessary. |
| Content type | JSON (`application/json`), except the preview (`audio/mpeg`) and render downloads (`video/mp4`) |
| Call from | The Aquakart **backend** only. Never ship the key or the CF service token to a browser or app. |

### Environment variables for the Aquakart backend (placeholders)

    AUREON_MUSIC_BASE_URL=https://api.spasta.online/api/v1/music      # to be confirmed by the owner
    AUREON_MUSIC_API_KEY=amk_xxxxxxxx_REPLACE_WITH_THE_ISSUED_KEY
    AUREON_MUSIC_CF_ACCESS_CLIENT_ID=REPLACE_WITH_CF_SERVICE_TOKEN_ID.access
    AUREON_MUSIC_CF_ACCESS_CLIENT_SECRET=REPLACE_WITH_CF_SERVICE_TOKEN_SECRET
    AUREON_MUSIC_TIMEOUT_SECONDS=30

Store the key and the CF secret in Aquakart's secret store. The key is shown once when it is issued; if it is lost, an
Aureon admin regenerates it (Settings → Music API → Regenerate), which revokes the old one at once.

Issuing it (Aureon admin, dashboard Settings → Music API): client slug `aquakart`, name `Aquakart CRM`, scopes
`music:read music:preview music:recommend music:render`; key `aquakart-music`, 365 days.

Checking it without putting it in shell history, process lists or logs (the key file is `0600`, read by curl
itself; only status codes are printed):

    umask 077; printf 'Authorization: Bearer %s\n' "$(cat /path/to/secret)" > ~/.aureon-music.hdr
    for p in health tracks; do
      curl -s -o /dev/null -w "$p %{http_code}\n" -H @"$HOME/.aureon-music.hdr" \
        -H "CF-Access-Client-Id: $CF_ID" -H "CF-Access-Client-Secret: $CF_SECRET" \
        "https://api.spasta.online/api/v1/music/$p"
    done
    rm -f ~/.aureon-music.hdr

Both should print `200`.

### Scopes Aquakart needs

| Scope | Used for |
|---|---|
| `music:read` | `GET /tracks`, `GET /tracks/{id}`, `GET /categories`, `GET /health`, `GET /stats` |
| `music:preview` | `GET /tracks/{id}/preview` (MP3, HTTP Range) |
| `music:recommend` | `POST /recommend` |
| `music:render` | `POST /render`, `GET /jobs/{id}`, `DELETE /jobs/{id}`, `POST /tracks/{id}/usage` |

### What the Aureon owner must set for Aquakart's renders

| Setting | Value |
|---|---|
| `MUSIC_FETCH_HOSTS` | Aquakart's image/CDN hosts the render inputs come from (exact names or `*.example.com`), e.g. `cdn.<aquakart-domain>`. Without it every render with images/video is refused (422 `fetch_disabled`); a URL on any other host is 422 `host_not_allowed`. |
| `MUSIC_DELIVERY_HOSTS` | Only if Aquakart wants `put` delivery: the host of its pre-signed upload URLs (e.g. its S3/R2 bucket host). |
| `MUSIC_PUBLIC_BASE_URL` | `https://api.spasta.online`, so job responses carry absolute signed URLs. |
| Client | Slug `aquakart`, scopes above, optional `rate_limit_per_minute` and `max_active_renders`. |

Input URLs must be `https://` on port 443 with a host name (no IP addresses, no credentials, no redirects). Images:
PNG, JPEG or WebP up to 8192 px; videos: MP4/MOV/WebM up to 4096 px and 600 s; 100 MiB per input by default.

## 2. Flow

1. **Pick music**: `POST /recommend` with the product/post text (or browse `GET /tracks` with filters), optionally
   play `GET /tracks/{id}/preview` in Aquakart's admin tool (proxy it through the backend).
2. **Render**: `POST /render` with an `idempotency_key` you derive from your own record (e.g. `aq-post-<postId>-v1`),
   the image(s)/video URL, the chosen `track_id`, and `external_ref` = your post id. Answer 202 (new) or 200 (replay).
3. **Poll** `GET /jobs/{id}` with backoff until `status` is `succeeded`, `failed`, `cancelled` or `expired`.
4. **Download** `output.url` (signed, short-lived; it needs no API key, but needs the CF headers while Access is on)
   and store the MP4 in Aquakart's own storage. Or use `put` delivery and skip this step.
5. **Clean up**: `DELETE /jobs/{id}` after you copied the file (removes the output now; otherwise it expires after 24 h).

Tracks Aquakart used are remembered: recommendations avoid them for `MUSIC_RECENT_USE_DAYS` (14) days. If you pick a
track without rendering through Aureon, record it with `POST /tracks/{id}/usage`.

Only tracks with a complete commercial licence record are ever recommended or rendered for Aquakart (default
`commercial: true`); a track that is not cleared is refused with 422 `licence_not_eligible`.

## 3. curl

    BASE=$AUREON_MUSIC_BASE_URL
    AUTH=(-H "Authorization: Bearer $AUREON_MUSIC_API_KEY"
          -H "CF-Access-Client-Id: $AUREON_MUSIC_CF_ACCESS_CLIENT_ID"
          -H "CF-Access-Client-Secret: $AUREON_MUSIC_CF_ACCESS_CLIENT_SECRET")

    # Browse: calm, commercially cleared water/nature tracks, 20 per page
    curl -sS "${AUTH[@]}" "$BASE/tracks?category=nature-water&commercial_only=true&max_energy=0.6&page=1&page_size=20"
    curl -sS "${AUTH[@]}" "$BASE/categories"
    curl -sS "${AUTH[@]}" "$BASE/tracks/$TRACK_ID"

    # Preview: first 64 KiB
    curl -sS "${AUTH[@]}" -H "Range: bytes=0-65535" -o preview.mp3 "$BASE/tracks/$TRACK_ID/preview"

    # Recommend
    curl -sS "${AUTH[@]}" -H "Content-Type: application/json" "$BASE/recommend" -d '{
      "title": "RO+UV water purifier",
      "description": "7-stage purification with mineral cartridge for safe drinking water",
      "product_category": "Water purifier",
      "brand_tone": "premium, calm, trustworthy",
      "target_duration_seconds": 10,
      "limit": 5
    }'

    # Render (9:16, 10 s, the recommended segment of the track)
    curl -sS "${AUTH[@]}" -H "Content-Type: application/json" \
         -H "Idempotency-Key: aq-post-1234-v1" "$BASE/render" -d '{
      "idempotency_key": "aq-post-1234-v1",
      "mode": "slideshow",
      "images": [{"url": "https://cdn.example.com/p/1234-a.jpg"},
                 {"url": "https://cdn.example.com/p/1234-b.jpg"}],
      "music": {"track_id": "'"$TRACK_ID"'", "fade_out_seconds": 1.5},
      "output": {"width": 1080, "height": 1920, "duration_seconds": 10},
      "external_ref": "post-1234"
    }'

    # Poll, download, clean up
    curl -sS "${AUTH[@]}" "$BASE/jobs/$JOB_ID"
    curl -sS -H "CF-Access-Client-Id: $AUREON_MUSIC_CF_ACCESS_CLIENT_ID" \
         -H "CF-Access-Client-Secret: $AUREON_MUSIC_CF_ACCESS_CLIENT_SECRET" \
         -o render.mp4 "$SIGNED_URL"
    curl -sS -X DELETE "${AUTH[@]}" "$BASE/jobs/$JOB_ID"

## 4. Node.js (built-in fetch, Node 18+)

```js
// aureonMusic.js: minimal client for the Aquakart backend.
const BASE = process.env.AUREON_MUSIC_BASE_URL;
const TIMEOUT_MS = Number(process.env.AUREON_MUSIC_TIMEOUT_SECONDS || 30) * 1000;

function headers(extra = {}) {
  const h = { Authorization: `Bearer ${process.env.AUREON_MUSIC_API_KEY}`, ...extra };
  if (process.env.AUREON_MUSIC_CF_ACCESS_CLIENT_ID) {
    h["CF-Access-Client-Id"] = process.env.AUREON_MUSIC_CF_ACCESS_CLIENT_ID;
    h["CF-Access-Client-Secret"] = process.env.AUREON_MUSIC_CF_ACCESS_CLIENT_SECRET;
  }
  return h;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const RETRYABLE = new Set([429, 502, 503, 504, 507]);

async function call(method, path, body, extraHeaders = {}) {
  for (let attempt = 1; ; attempt++) {
    const res = await fetch(`${BASE}${path}`, {
      method,
      headers: headers(body ? { "Content-Type": "application/json", ...extraHeaders } : extraHeaders),
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (res.ok) return res.status === 204 ? null : res.json();
    const err = await res.json().catch(() => ({}));
    if (RETRYABLE.has(res.status) && attempt < 5) {
      const wait = Number(res.headers.get("retry-after")) || Math.min(30, 2 ** attempt);
      await sleep(wait * 1000);
      continue; // safe: renders are idempotent by idempotency_key
    }
    const code = err?.detail?.code ?? res.status;
    throw Object.assign(new Error(`Aureon Music ${method} ${path}: ${code}`), { status: res.status, detail: err.detail });
  }
}

export const listTracks = (q = "category=nature-water&commercial_only=true") => call("GET", `/tracks?${q}`);
export const recommend = (brief) => call("POST", "/recommend", { target_duration_seconds: 10, limit: 5, ...brief });

export async function renderPost({ postId, imageUrls, trackId, version = 1 }) {
  const key = `aq-post-${postId}-v${version}`;
  const { job } = await call("POST", "/render", {
    idempotency_key: key,
    mode: imageUrls.length > 1 ? "slideshow" : "image",
    images: imageUrls.map((url) => ({ url })),
    music: { track_id: trackId },
    output: { width: 1080, height: 1920, duration_seconds: 10 },
    external_ref: `post-${postId}`,
  }, { "Idempotency-Key": key });
  return waitForJob(job.id);
}

export async function waitForJob(jobId, { maxWaitMs = 10 * 60_000 } = {}) {
  const started = Date.now();
  let delay = 2000;
  for (;;) {
    const job = await call("GET", `/jobs/${jobId}`);
    if (["succeeded", "failed", "cancelled", "expired"].includes(job.status)) return job;
    if (Date.now() - started > maxWaitMs) throw new Error(`render ${jobId} still ${job.status}`);
    await sleep(delay);
    delay = Math.min(15000, Math.round(delay * 1.5));
  }
}

export async function downloadAndRelease(job, saveStream) {
  if (job.status !== "succeeded" || !job.output?.url) throw new Error(`render not available: ${job.error_code}`);
  const res = await fetch(job.output.url, { headers: headers(), signal: AbortSignal.timeout(120_000) });
  if (!res.ok) throw new Error(`download failed: ${res.status}`); // 403 = link expired: GET the job again
  await saveStream(res.body, job.output.sha256); // verify sha256 after saving
  await call("DELETE", `/jobs/${job.id}`);
}
```

(The signed URL needs no API key; sending it is harmless. The CF headers are what matter while Access is on.)

## 5. Python (httpx)

```python
"""aureon_music.py: minimal client for the Aquakart backend (httpx >= 0.27)."""

import hashlib
import os
import time

import httpx

BASE = os.environ["AUREON_MUSIC_BASE_URL"]
RETRYABLE = {429, 502, 503, 504, 507}


def _headers() -> dict[str, str]:
    h = {"Authorization": f"Bearer {os.environ['AUREON_MUSIC_API_KEY']}"}
    if os.environ.get("AUREON_MUSIC_CF_ACCESS_CLIENT_ID"):
        h["CF-Access-Client-Id"] = os.environ["AUREON_MUSIC_CF_ACCESS_CLIENT_ID"]
        h["CF-Access-Client-Secret"] = os.environ["AUREON_MUSIC_CF_ACCESS_CLIENT_SECRET"]
    return h


client = httpx.Client(
    base_url=BASE,
    headers=_headers(),
    timeout=float(os.environ.get("AUREON_MUSIC_TIMEOUT_SECONDS", "30")),
)


def call(method: str, path: str, **kw) -> dict | None:
    for attempt in range(1, 6):
        r = client.request(method, path, **kw)
        if r.is_success:
            return None if r.status_code == 204 else r.json()
        if r.status_code in RETRYABLE and attempt < 5:
            time.sleep(float(r.headers.get("retry-after") or min(30, 2**attempt)))
            continue
        detail = (
            r.json().get("detail")
            if r.headers.get("content-type", "").startswith("application/json")
            else None
        )
        raise RuntimeError(f"Aureon Music {method} {path}: {r.status_code} {detail}")
    raise AssertionError("unreachable")


def recommend(title: str, description: str, category: str = "Water purifier") -> list[dict]:
    body = {
        "title": title,
        "description": description,
        "product_category": category,
        "brand_tone": "premium, calm",
        "target_duration_seconds": 10,
        "limit": 5,
    }
    return call("POST", "/recommend", json=body)["items"]


def render_post(post_id: str, image_urls: list[str], track_id: str, version: int = 1) -> dict:
    key = f"aq-post-{post_id}-v{version}"
    body = {
        "idempotency_key": key,
        "mode": "slideshow" if len(image_urls) > 1 else "image",
        "images": [{"url": u} for u in image_urls],
        "music": {"track_id": track_id},
        "output": {"width": 1080, "height": 1920, "duration_seconds": 10},
        "external_ref": f"post-{post_id}",
    }
    job = call("POST", "/render", json=body, headers={"Idempotency-Key": key})["job"]
    delay, deadline = 2.0, time.monotonic() + 600
    while job["status"] in ("queued", "running"):
        if time.monotonic() > deadline:
            raise TimeoutError(f"render {job['id']} still {job['status']}")
        time.sleep(delay)
        delay = min(15.0, delay * 1.5)
        job = call("GET", f"/jobs/{job['id']}")
    return job


def download_and_release(job: dict, dest_path: str) -> None:
    if job["status"] != "succeeded" or not job["output"]["url"]:
        raise RuntimeError(f"render not available: {job['status']} {job.get('error_code')}")
    digest = hashlib.sha256()
    with httpx.stream("GET", job["output"]["url"], headers=_headers(), timeout=120) as r:
        r.raise_for_status()  # 403: the link expired; GET the job again for a fresh one
        with open(dest_path, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
                digest.update(chunk)
    if digest.hexdigest() != job["output"]["sha256"]:
        raise RuntimeError("downloaded render does not match its sha256")
    call("DELETE", f"/jobs/{job['id']}")
```

### PUT delivery instead of downloading

Ask Aquakart's storage for a pre-signed PUT URL for `video/mp4` (valid for at least 30 minutes) and send:

    "delivery": {"type": "put", "url": "https://<bucket-host>/<path>?X-Amz-Signature=...", "content_type": "video/mp4"}

The host must be in `MUSIC_DELIVERY_HOSTS`. When the job succeeds, `delivery.status` is `delivered` (with
`http_status`), and `output.url` is `null`. A failed upload fails the job with `delivery_failed`.

## 6. Errors and retries

Errors are `{"detail": {"code": "...", "message": "..."}}` (validation errors: `{"detail": [ ... ]}`).

| Status | Typical codes | What to do |
|---|---|---|
| 400 | — | Fix the request |
| 401 | `unauthorized` | Key missing, wrong, revoked or expired, or client disabled. Do not retry; alert ops |
| 403 | `insufficient_scope` (with `required`), `invalid_signature` (download link bad/expired), `client_required` | Scope: ask the Aureon admin. Expired link: `GET /jobs/{id}` for a fresh URL. A 403 HTML page from Cloudflare means the CF service-token headers are missing or wrong |
| 404 | `not_found`, `preview_not_ready`, `track_not_found`, `not_available` | Wrong id, another client's job, preview not made yet, or output already removed/expired |
| 409 | `idempotency_conflict`, `track_not_ready` | Same key with a different body: use a new key (e.g. bump `-vN`) for a new render; never reuse a key for different content |
| 413 | `too_large` | Upload too big (Aquakart does not upload; inputs over `MUSIC_FETCH_MAX_BYTES` fail the job with `too_large`) |
| 415 | `unsupported_format` | Not an audio file (uploads only) |
| 422 | `licence_not_eligible`, `host_not_allowed`, `ip_literal_refused`, `scheme_refused`, `port_refused`, `fetch_disabled`, `duration_too_long`, `too_many_inputs`, `idempotency_key_mismatch`, validation list | Fix the request; `host_not_allowed`: the image host must be added to `MUSIC_FETCH_HOSTS` by the Aureon owner |
| 429 | `rate_limited`, `too_many_failed_attempts`, `queue_full`, `too_many_active_jobs` | Wait `Retry-After` seconds (or back off 2, 4, 8… s for the render caps) and retry the same request |
| 503 | `music_disabled` | Service switched off; retry later with backoff, alert ops if it persists |
| 507 | `insufficient_storage` | Aureon's disk guard; retry later (minutes), alert ops |

Job failures (`status: failed`) carry a stable `error_code`: `too_large`, `http_error`, `redirect_refused`,
`address_refused`, `dns_failed`, `invalid_image`, `invalid_video`, `track_unavailable`, `render_failed`,
`tool_timeout`, `output_invalid`, `delivery_failed`, `worker_stopped`, `internal_error`. Aureon already retried the
retryable ones; to try again, submit with a **new** idempotency key.

Retry guidance:

- `POST /render` is idempotent per `idempotency_key`: after a timeout or a 5xx, resend exactly the same body with the
  same key; you get the same job back (200, `created: false`), never a duplicate render.
- Poll `GET /jobs/{id}` with exponential backoff (2 s → 15 s); a 10 s render usually finishes within a few seconds
  of being claimed, but jobs queue behind each other (one render at a time by default).
- Respect `Retry-After` on every 429. Do not retry 401/403/404/409/422 unchanged.
- Signed URLs live 1 h (and never past the output's 24 h expiry). Download promptly; if a link expired, `GET` the job
  for a new one while the job is still `succeeded`.
