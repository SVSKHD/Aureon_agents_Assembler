"""What each platform accepts, checked when a post is approved and again when it is scheduled,
so a wrong format or a caption that is too long is reported then and not at posting time.

Limits are those in the platforms' documentation (docs/54-studio.md names the pages). Duration,
size, codec and frame rate come from FFprobe's facts of the registered file. A file registered
without them is only checked by the platform.
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

from app.studio.errors import StudioError

MIB = 1024**2
GIB = 1024**3
JPEG = ("image/jpeg",)
MP4 = ("video/mp4", "video/quicktime")
VIDEO_LIMITS = {
    ("instagram", "reel"): 300 * MIB,
    ("instagram", "story"): 100 * MIB,
    ("instagram", "carousel"): 300 * MIB,
    ("threads", "video"): GIB,
    ("threads", "carousel"): GIB,
    ("youtube", "video"): 256 * GIB,
    ("youtube", "short"): 256 * GIB,
}
# (shortest, longest) in seconds. A carousel's own video limits are not documented.
SECONDS = {
    ("instagram", "reel"): (3, 15 * 60),
    ("instagram", "story"): (3, 60),
    ("threads", "video"): (0, 5 * 60),
    ("threads", "carousel"): (0, 5 * 60),
    ("youtube", "video"): (0, 12 * 3600),
    ("youtube", "short"): (0, 3 * 60),
}
OPTIONS: dict[str, dict[str, type]] = {
    "instagram": {"share_to_feed": bool},
    "threads": {},
    "youtube": {
        "privacy": str,
        "made_for_kids": bool,
        "synthetic_media": bool,
        "category_id": str,
        "tags": str,
        "notify_subscribers": bool,
    },
}


def _bad(code: str, message: str) -> StudioError:
    return StudioError(422, code, message)


def _image(m: dict[str, Any], platform: str) -> None:
    allowed = JPEG if platform == "instagram" else (*JPEG, "image/png")
    if m["mediaType"] not in allowed:
        kinds = " or ".join(t.removeprefix("image/").upper() for t in allowed)
        raise _bad(
            "unsupported_image", f"{platform} accepts {kinds} images; {m['assetId']} is not."
        )
    if m["bytes"] > 8 * MIB:
        raise _bad("image_too_large", f"{m['assetId']} is over {platform}'s 8 MB image limit.")


def _video(m: dict[str, Any] | None, platform: str, post_type: str) -> None:
    if m is None:
        raise _bad("video_required", f"A {platform} {post_type} needs a video.")
    if m["mediaType"] not in MP4:
        raise _bad("unsupported_video", f"{platform} accepts MP4 or MOV; {m['assetId']} is not.")
    if m["bytes"] > VIDEO_LIMITS[(platform, post_type)]:
        raise _bad("video_too_large", f"{m['assetId']} is over {platform}'s size limit.")


def check_facts(m: dict[str, Any], facts: dict[str, Any], platform: str, post_type: str) -> None:
    """What only the file's contents tell."""
    name = m["assetId"]
    if facts.get("kind") == "image":
        ratio = facts["width"] / facts["height"]
        # A rounding pixel is not a wrong format.
        if platform == "instagram" and post_type in ("image", "carousel"):
            if not 0.795 <= ratio <= 1.915:
                raise _bad(
                    "unsupported_ratio", f"{name}: Instagram accepts 4:5 to 1.91:1 in the feed."
                )
        elif platform == "threads" and not 0.1 <= ratio <= 10:
            raise _bad("unsupported_ratio", f"{name}: Threads accepts up to 10:1.")
        return
    if facts.get("kind") != "video":
        return
    seconds = facts["seconds"]
    low, high = SECONDS.get((platform, post_type), (0, float("inf")))
    if not low <= seconds <= high + 0.05:
        limit = f"{low} to {high}" if low else f"at most {high}"
        raise _bad(
            "unsupported_duration",
            f"{name} is {seconds:.1f} s long; a {platform} {post_type} has {limit} seconds.",
        )
    if post_type == "short" and facts["width"] > facts["height"]:
        raise _bad("unsupported_ratio", "A YouTube Short is square or vertical.")
    if platform == "youtube":
        return
    fps = float(Fraction(facts["fps"]))
    if facts["codec"] not in ("h264", "hevc") or facts.get("audio") not in (None, "aac"):
        raise _bad("unsupported_video", f"{name}: {platform} needs H.264 or HEVC, and AAC sound.")
    if not 22.9 <= fps <= 60.01:
        raise _bad("unsupported_video", f"{name}: {platform} needs 23 to 60 frames per second.")
    if facts["width"] > 1920:
        raise _bad("unsupported_video", f"{name}: {platform} accepts at most 1920 pixels width.")
    if (facts.get("sampleRate") or 0) > 48_000:
        raise _bad("unsupported_video", f"{name}: {platform} accepts at most 48 kHz sound.")


def is_image(m: dict[str, Any]) -> bool:
    return str(m["mediaType"]).startswith("image/")


def _options(d: dict[str, Any]) -> None:
    known = OPTIONS[d["platform"]]
    for key, value in d["options"].items():
        if key not in known or type(value) is not known[key]:
            raise _bad("unsupported_option", f"{d['platform']} has no such option value: {key}.")
    if d["platform"] != "youtube":
        return
    if d["options"].get("privacy", "public") not in ("public", "unlisted", "private"):
        raise _bad("unsupported_option", "privacy is public, unlisted or private.")
    if "made_for_kids" not in d["options"]:
        raise _bad("made_for_kids_required", "Say whether this video is made for kids.")
    if not re.fullmatch(r"\d{1,3}", d["options"].get("category_id", "22")):
        raise _bad("unsupported_option", "category_id is a YouTube category number.")
    if len(d["options"].get("tags", "")) > 500:
        raise _bad("tags_too_long", "YouTube accepts 500 characters of tags.")


def threads_length(text: str) -> int:
    """Characters, with an emoji counted as its UTF-8 bytes."""
    return sum(len(c.encode()) if ord(c) >= 0x1F000 or 0x2600 <= ord(c) <= 0x27BF else 1
               for c in text)  # fmt: skip


def check(d: dict[str, Any], video: dict[str, Any] | None, cover: dict[str, Any] | None) -> None:
    """`d` is one destination of an approval artifact. Raises a StudioError naming the reason."""
    platform, kind, media, caption = d["platform"], d["postType"], d["media"], d["caption"]
    _options(d)
    if media and (platform == "youtube" or kind == "reel"):
        raise _bad("media_count", f"A {platform} {kind} uses the approved video, no other media.")
    if platform == "youtube":
        _video(video, platform, kind)
        if not d["title"].strip() or len(d["title"]) > 100:
            raise _bad("title_length", "A YouTube title has 1 to 100 characters.")
        if any(c in d["title"] + caption for c in "<>"):
            raise _bad("invalid_characters", "YouTube titles and descriptions cannot have < or >.")
        if len(caption.encode()) > 5000:
            raise _bad("caption_too_long", "A YouTube description has at most 5,000 bytes.")
        if cover and cover["mediaType"] not in (*JPEG, "image/png"):
            raise _bad("unsupported_image", "A YouTube thumbnail must be JPEG or PNG.")
        return
    if platform == "instagram":
        if len(caption) > 2200:
            raise _bad("caption_too_long", "An Instagram caption has at most 2,200 characters.")
        if len(re.findall(r"#\w", caption)) > 30:
            raise _bad("too_many_hashtags", "Instagram accepts at most 30 hashtags.")
        if len(re.findall(r"(?<!\w)@\w", caption)) > 20:
            raise _bad("too_many_mentions", "Instagram accepts at most 20 mentions.")
        if kind == "reel":
            _video(video, platform, kind)
            if cover:
                _image(cover, platform)
            return
        if kind == "story":
            if len(media) > 1:
                raise _bad("media_count", "A story has one image or video.")
            if media and is_image(media[0]):
                _image(media[0], platform)
            else:
                _video(media[0] if media else video, platform, kind)
            return
    elif threads_length(caption) > 500:
        raise _bad("caption_too_long", "A Threads post has at most 500 characters.")
    if kind == "text":
        if media:
            raise _bad("media_count", "A text post has no media.")
        if not caption.strip():
            raise _bad("text_required", "A text post needs text.")
    elif kind == "video":
        if len(media) > 1:
            raise _bad("media_count", "A video post has one video.")
        _video(media[0] if media else video, platform, kind)
    elif kind == "image":
        if len(media) != 1 or not is_image(media[0]):
            raise _bad("media_count", "An image post has exactly one image.")
        _image(media[0], platform)
    elif kind == "carousel":
        if not 2 <= len(media) <= 20:
            raise _bad("media_count", "A carousel has 2 to 20 images or videos.")
        for m in media:
            if is_image(m):
                _image(m, platform)
            else:
                _video(m, platform, kind)
