"""When words are said: spelling from the script, times from the recording."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.studio import StudioAsset
from app.studio import speech
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings

HEARD = [
    ["the", 0.0, 0.2, 0.9], ["dead", 0.2, 0.5, 0.6], ["lift", 0.5, 0.9, 0.7],
    ["trains", 1.4, 1.8, 0.9], ["markus", 1.8, 2.3, 0.5], ["um", 2.3, 2.5, 0.4],
    ["today", 2.6, 3.0, 0.9],
]  # fmt: skip


def test_a_script_corrects_the_spelling_and_never_the_time() -> None:
    got = speech.align(HEARD, "The deadlift trains Marcus today.")
    assert [w[0] for w in got] == ["The", "deadlift", "trains", "Marcus", "um", "today."]
    assert got[1] == ["deadlift", 0.2, 0.9, 0.6]  # two words that were heard are one
    assert got[3][1:3] == [1.8, 2.3] and got[4] == HEARD[5]  # said without standing in the script
    # One heard as one, written as two: the time is shared out by their length.
    (a, b) = speech.align([["warmup", 1.0, 2.0, 0.8]], "warm up")
    assert a[:3] == ["warm", 1.0, 1.667] and b[:3] == ["up", 1.667, 2.0]


def test_what_was_not_heard_gets_no_time_and_another_sentence_is_not_overwritten() -> None:
    assert [w[0] for w in speech.align(HEARD[:1], "The end of it")] == ["The"]
    assert speech.align([["water", 0.0, 0.5, 0.9]], "Protein") == [["water", 0.0, 0.5, 0.9]]
    # Telugu vowels are marks; two words that differ in them alone are different words.
    assert speech.plain("నీరు,") == "నీరు" != speech.plain("నారు")
    assert speech.align([["నీరు", 0.0, 0.5, 0.9]], "నీరు,")[0][0] == "నీరు,"


def test_times_go_forward_and_stay_inside_the_file() -> None:
    given = [["a", 0.0, 1.0, 1.0], ["b", 0.8, 1.5, 1.0], ["c", 1.2, 1.4, 1.0], ["d", 1.9, 9.0, 1.0]]
    assert speech.checked(given, 2.0) == [
        ["a", 0.0, 1.0, 1.0], ["b", 1.0, 1.5, 1.0], ["d", 1.9, 2.0, 1.0],
    ]  # fmt: skip


def test_the_recogniser_is_found_by_language(tmp_path: Path) -> None:
    s = StudioSettings(STUDIO_SPEECH_DIR=str(tmp_path / "s"))
    assert speech.find(s, "en") is None and speech.languages(tmp_path, s) == []
    (tmp_path / ".speech.json").write_text('["any"]')  # the worker's note: the API has no folder
    assert speech.languages(tmp_path, s) == ["any"]
    for name in ("en", "any"):
        (tmp_path / "s" / "models" / name).mkdir(parents=True)
        (tmp_path / "s" / "models" / name / "model.bin").write_bytes(b"x")
    (tmp_path / "s" / "site").mkdir()
    for ask, got in (("en", "en"), ("te", "any"), (None, "any")):
        there = speech.find(s, ask)
        assert there is not None and there.model.name == got
    assert speech.find(StudioSettings(), "en") is None
    assert not speech.understands(["en"], "te") and not speech.understands(["en"], None)


def test_a_file_without_sound_has_no_words() -> None:
    for facts in ({"kind": "image"}, {"seconds": 3.0, "audio": None}):
        with pytest.raises(StudioError) as e:
            speech.sound_of(StudioAsset(meta={"media": facts}))
        assert e.value.code == "no_sound"
    with pytest.raises(StudioError):
        speech.sound_of(StudioAsset(meta={"media": {"seconds": 4000, "audio": "aac"}}))
