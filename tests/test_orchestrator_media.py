"""Voice and Sound Studio interfaces (app/orchestrator/voice.py, sound.py; docs/44). Pure logic:
no audio, no models, no network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.orchestrator import sound, voice
from app.orchestrator.sound import AudioAsset, License, ReelKind, SoundError
from app.orchestrator.voice import VoiceError, VoiceEvent, VoiceProfile

NOW = datetime(2026, 12, 16, tzinfo=UTC)


def _music(**over: object) -> AudioAsset:
    base: dict[str, object] = {
        "id": "trk-001",
        "kind": "music",
        "source": "licensed_library",
        "duration_seconds": 30.0,
        "license": License(
            commercial_use="allowed",
            spdx="LicenseRef-Library-Commercial",
            evidence="contracts/library-2026.pdf#p3",
            expires_at=NOW + timedelta(days=365),
        ),
    }
    base.update(over)
    return AudioAsset(**base)  # type: ignore[arg-type]


def _narration(**over: object) -> AudioAsset:
    base: dict[str, object] = {
        "id": "nar-001",
        "kind": "narration",
        "source": "generated_tts",
        "duration_seconds": 20.0,
        "license": License(
            commercial_use="allowed", spdx="LicenseRef-Voice-Commercial", evidence="voice-eula"
        ),
    }
    base.update(over)
    return AudioAsset(**base)  # type: ignore[arg-type]


# --- voice ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("lang", ["te", "en", "hi"])
def test_the_three_supported_languages_build_profiles(lang: str) -> None:
    assert VoiceProfile(id="p", language=lang, provider="kokoro", voice_name="v").language == lang


@pytest.mark.parametrize("lang", ["fr", "ta", "", "EN"])
def test_other_languages_are_refused(lang: str) -> None:
    with pytest.raises(VoiceError):
        VoiceProfile(id="p", language=lang, provider="kokoro", voice_name="v")


def test_profile_ranges_are_enforced() -> None:
    with pytest.raises(VoiceError):
        VoiceProfile(id="p", language="en", provider="x", voice_name="v", speaking_rate=3)
    with pytest.raises(VoiceError):
        VoiceProfile(id="p", language="en", provider="x", voice_name="v", pitch_semitones=40)


def test_voice_events_have_a_closed_set_of_types() -> None:
    ok = VoiceEvent(session_id="s1", seq=1, type="interrupted", data={"by": "user"})
    assert ok.as_dict()["schema"] == voice.EVENT_SCHEMA
    with pytest.raises(VoiceError):
        VoiceEvent(session_id="s1", seq=1, type="shout")
    with pytest.raises(VoiceError):
        VoiceEvent(session_id="s1", seq=0, type="session_started")


def test_every_brief_provider_is_declared_with_an_honest_status() -> None:
    expected = {
        "gemini-live",
        "indicf5",
        "indic-parler-tts",
        "kokoro",
        "chatterbox",
        "faster-whisper",
        "silero-vad",
        "openwakeword",
    }
    assert expected == set(voice.PROVIDERS)
    statuses = {voice.provider_status(n)["status"] for n in expected}
    assert statuses <= {"not_deployed", "blocked"}  # nothing is claimed available
    assert voice.provider_status("gemini-live")["status"] == "blocked"


def test_gemini_is_blocked_not_quietly_routed() -> None:
    assert "gemini-live" not in voice.usable_providers("live", "en")
    assert "Gemini" in voice.provider_status("gemini-live")["reason"]


def test_usable_providers_respect_language_and_kind() -> None:
    assert "indicf5" in voice.usable_providers("tts", "te")
    assert "kokoro" not in voice.usable_providers("tts", "te")  # English-only
    assert "faster-whisper" in voice.usable_providers("stt", "hi")
    assert voice.usable_providers("vad", "te") == ["silero-vad"]  # language-agnostic
    with pytest.raises(VoiceError):
        voice.usable_providers("tts", "fr")


# --- commercial licence


def test_a_clearly_licensed_asset_is_usable() -> None:
    decision = sound.commercial_use(_music(), now=NOW)
    assert decision.allowed and decision.reason == "licensed for commercial use"


@pytest.mark.parametrize(
    ("lic", "reason"),
    [
        (License(commercial_use="unknown", evidence="x"), "not established"),
        (License(commercial_use="prohibited", evidence="x"), "prohibits"),
        (License(commercial_use="allowed"), "no licence evidence"),
        (
            License(commercial_use="allowed", evidence="x", expires_at=NOW - timedelta(days=1)),
            "expired",
        ),
    ],
)
def test_anything_not_clearly_licensed_is_refused(lic: License, reason: str) -> None:
    decision = sound.commercial_use(_music(license=lic), now=NOW)
    assert not decision.allowed and reason in decision.reason


def test_a_user_upload_needs_the_uploader_to_confirm_rights() -> None:
    upload = _music(source="user_upload", uploader_confirmed_rights=False)
    assert not sound.commercial_use(upload, now=NOW).allowed
    confirmed = _music(source="user_upload", uploader_confirmed_rights=True)
    assert sound.commercial_use(confirmed, now=NOW).allowed


def test_generated_narration_needs_the_voice_licence_recorded() -> None:
    no_spdx = _narration(license=License(commercial_use="allowed", evidence="eula"))
    assert not sound.commercial_use(no_spdx, now=NOW).allowed
    assert sound.commercial_use(_narration(), now=NOW).allowed


def test_third_party_audio_is_never_assumed_licensed_by_default() -> None:
    default = License(commercial_use="unknown")
    assert not sound.commercial_use(_music(license=default), now=NOW).allowed


def test_asset_ids_and_durations_are_bounded() -> None:
    with pytest.raises(SoundError):
        _music(id="../etc")
    with pytest.raises(SoundError):
        _music(duration_seconds=0)


# --- Reel recipes


def test_a_silent_reel_needs_no_audio() -> None:
    assert sound.validate_reel(ReelKind.SILENT, {}, now=NOW) == []


def test_a_silent_reel_with_a_track_is_refused() -> None:
    problems = sound.validate_reel(ReelKind.SILENT, {"music": _music()}, now=NOW)
    assert any("does not use a music track" in p for p in problems)


def test_music_and_narration_reel_needs_both_licensed() -> None:
    both = {"music": _music(), "narration": _narration()}
    assert sound.validate_reel(ReelKind.IMAGE_WITH_MUSIC_AND_NARRATION, both, now=NOW) == []
    only_music = {"music": _music()}
    problems = sound.validate_reel(ReelKind.IMAGE_WITH_MUSIC_AND_NARRATION, only_music, now=NOW)
    assert any("needs a narration track" in p for p in problems)


def test_an_unlicensed_track_blocks_the_reel_with_a_reason() -> None:
    bad = _music(license=License(commercial_use="unknown"))
    problems = sound.validate_reel(ReelKind.IMAGE_WITH_MUSIC, {"music": bad}, now=NOW)
    assert problems and "trk-001" in problems[0]


def test_a_sound_effect_cannot_stand_in_for_music() -> None:
    sfx = _music(kind="sfx")
    problems = sound.validate_reel(ReelKind.IMAGE_WITH_MUSIC, {"music": sfx}, now=NOW)
    assert any("is sfx, not music" in p for p in problems)


# --- FFmpeg plan


def test_the_ffmpeg_plan_is_an_argument_list_never_a_shell_string() -> None:
    argv = sound.ffmpeg_plan(
        ReelKind.SILENT,
        image="/data/reels/in/photo.png",
        output="/data/reels/out/reel.mp4",
        duration_seconds=12,
    )
    assert isinstance(argv, list) and argv[0] == "ffmpeg"
    assert "-an" in argv and argv[-1] == "/data/reels/out/reel.mp4"
    assert all(isinstance(a, str) for a in argv)


def test_the_plan_maps_each_recipe_to_its_inputs() -> None:
    both = sound.ffmpeg_plan(
        ReelKind.IMAGE_WITH_MUSIC_AND_NARRATION,
        image="/data/reels/in/p.png",
        music="/data/reels/in/m.mp3",
        narration="/data/reels/in/n.mp3",
        output="/data/reels/out/r.mp4",
        duration_seconds=20,
    )
    assert "amix=inputs=2:duration=shortest[a]" in " ".join(both)
    with pytest.raises(SoundError):
        sound.ffmpeg_plan(
            ReelKind.IMAGE_WITH_MUSIC,
            image="/data/reels/in/p.png",
            output="/data/reels/out/r.mp4",
            duration_seconds=10,
        )  # music recipe without a music input


@pytest.mark.parametrize(
    "bad",
    ["/etc/passwd", "relative/p.png", "/data/reels/../../etc/x", "/tmp/x.png", "/data/other/x.png"],
)
def test_paths_outside_the_reels_root_are_refused(bad: str) -> None:
    with pytest.raises(SoundError):
        sound.ffmpeg_plan(
            ReelKind.SILENT, image=bad, output="/data/reels/out/r.mp4", duration_seconds=5
        )


def test_reel_length_is_bounded() -> None:
    with pytest.raises(SoundError):
        sound.ffmpeg_plan(
            ReelKind.SILENT,
            image="/data/reels/in/p.png",
            output="/data/reels/out/r.mp4",
            duration_seconds=500,
        )
