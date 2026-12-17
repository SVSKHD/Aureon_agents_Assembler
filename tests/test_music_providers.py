"""Provider registry and licence rules (app/music/providers.py)."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.models.music import MusicTrack
from app.music import providers
from app.music.contracts import MusicError
from app.music.providers import (
    PROVIDERS,
    ProviderSpec,
    eligible_for_commercial_use,
    get_provider,
    licence_problems,
    register_provider,
    unregister_provider,
    validate_metadata,
)
from app.music.scopes import PROVIDERS as VOCAB_PROVIDERS
from app.schemas.music import TrackMetadataIn

NOW = datetime(2026, 12, 1, tzinfo=UTC)
EVIDENCE = {"document_url": "https://example.com/licence", "captured_at": "2026-11-01"}


def _track(**kw: Any) -> MusicTrack:
    base: dict[str, Any] = {
        "provider": "pixabay",
        "licence_status": "allowed",
        "licence_evidence": dict(EVIDENCE),
        "commercial_use": True,
        "licence_expires_at": None,
    }
    base.update(kw)
    return MusicTrack(**base)


def _codes(problems: list[str]) -> list[str]:
    return [p.split(":", 1)[0] for p in problems]


def test_builtin_registry() -> None:
    assert set(VOCAB_PROVIDERS) <= set(PROVIDERS)
    for pid in ("pixabay", "mixkit"):
        spec = get_provider(pid)
        assert spec.api_download is False
        assert spec.import_hosts == ()
        assert spec.licence_url and spec.licence_url.startswith("https://")
        assert "could not be verified" in spec.notes
        assert spec.requires_rights_confirmation is False
    assert get_provider("pixabay").licence_url == "https://pixabay.com/service/license-summary/"
    assert get_provider("mixkit").licence_url == "https://mixkit.co/license/"
    assert get_provider("manual").requires_rights_confirmation is True
    with pytest.raises(MusicError) as exc:
        get_provider("nope")
    assert exc.value.code == "unknown_provider"


def test_eligible_track() -> None:
    t = _track()
    assert licence_problems(t, NOW) == []
    assert eligible_for_commercial_use(t, NOW)
    # A reference alone is evidence too.
    assert licence_problems(_track(licence_evidence={"reference": "INV-1"}), NOW) == []


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"licence_status": "prohibited"}, "licence_prohibited"),
        ({"licence_status": "unknown"}, "licence_not_established"),
        ({"licence_status": None}, "licence_not_established"),
        ({"licence_expires_at": NOW - timedelta(seconds=1)}, "licence_expired"),
        ({"licence_expires_at": NOW}, "licence_expired"),
        ({"licence_evidence": {}}, "no_licence_evidence"),
        ({"licence_evidence": {"document_url": " ", "notes": "x"}}, "no_licence_evidence"),
        ({"licence_evidence": None}, "no_licence_evidence"),
        ({"commercial_use": False}, "commercial_use_not_allowed"),
        ({"commercial_use": None}, "commercial_use_not_allowed"),
        ({"provider": "manual"}, "rights_not_confirmed"),
        ({"provider": "gone"}, "unknown_provider"),
    ],
)
def test_each_rule_refuses(kw: dict[str, Any], code: str) -> None:
    problems = licence_problems(_track(**kw), NOW)
    assert _codes(problems) == [code]
    assert not eligible_for_commercial_use(_track(**kw), NOW)


def test_rule_order_and_all_reported() -> None:
    t = _track(
        provider="manual",
        licence_status="prohibited",
        licence_expires_at=NOW - timedelta(days=1),
        licence_evidence={},
        commercial_use=False,
    )
    assert _codes(licence_problems(t, NOW)) == [
        "licence_prohibited",
        "licence_expired",
        "no_licence_evidence",
        "commercial_use_not_allowed",
        "rights_not_confirmed",
    ]


def test_manual_with_rights_and_future_expiry_ok() -> None:
    t = _track(
        provider="manual",
        licence_evidence={**EVIDENCE, "rights_confirmed_by": "aquakart"},
        licence_expires_at=NOW + timedelta(days=1),
    )
    assert licence_problems(t, NOW) == []
    # Naive datetimes are read as UTC.
    t.licence_expires_at = datetime(2026, 11, 30)
    assert _codes(licence_problems(t, NOW)) == ["licence_expired"]


def _meta(**kw: Any) -> TrackMetadataIn:
    return TrackMetadataIn.model_validate({"title": "T", "artist": "A", **kw})


def test_validate_metadata_ok() -> None:
    assert validate_metadata(_meta(provider="pixabay")) == []
    assert validate_metadata(_meta(provider="manual", rights_confirmed=True)) == []
    assert (
        validate_metadata(
            _meta(
                provider="mixkit",
                licence_status="allowed",
                commercial_use=True,
                licence_evidence={"reference": "LIC-42"},
            )
        )
        == []
    )


@pytest.mark.parametrize(
    ("kw", "codes"),
    [
        ({"provider": "unknown-provider"}, ["unknown_provider"]),
        ({}, ["rights_not_confirmed"]),  # provider defaults to manual
        ({"provider": "manual", "rights_confirmed": False}, ["rights_not_confirmed"]),
        ({"provider": "pixabay", "licence_status": "allowed"}, ["no_licence_evidence"]),
        (
            {"provider": "pixabay", "licence_status": "unknown", "commercial_use": True},
            ["commercial_use_without_licence"],
        ),
        (
            {"provider": "pixabay", "licence_status": "prohibited", "commercial_use": True},
            ["commercial_use_without_licence"],
        ),
    ],
)
def test_validate_metadata_refusals(kw: dict[str, Any], codes: list[str]) -> None:
    assert _codes(validate_metadata(_meta(**kw))) == codes


@pytest.fixture
def future_provider() -> Iterator[ProviderSpec]:
    spec = ProviderSpec(
        id="acme-audio",
        label="Acme Audio",
        licence_name="Acme Licence",
        licence_url="https://acme.example/licence",
        api_download=False,
        import_hosts=(),
        requires_rights_confirmation=True,
        notes="test",
    )
    register_provider(spec)
    yield spec
    unregister_provider(spec.id)


def test_future_provider_registration(future_provider: ProviderSpec) -> None:
    assert PROVIDERS["acme-audio"] is future_provider
    assert "acme-audio" in providers.rights_providers()
    assert _codes(validate_metadata(_meta(provider="acme-audio"))) == ["rights_not_confirmed"]
    assert validate_metadata(_meta(provider="acme-audio", rights_confirmed=True)) == []
    t = _track(provider="acme-audio")
    assert _codes(licence_problems(t, NOW)) == ["rights_not_confirmed"]
    with pytest.raises(ValueError, match="already registered"):
        register_provider(future_provider)
    register_provider(future_provider, replace=True)


def test_register_refuses_bad_ids_and_builtin_removal() -> None:
    bad = ProviderSpec("Bad Id", "x", "x", None, False, (), False, "")
    with pytest.raises(ValueError, match="bad provider id"):
        register_provider(bad)
    with pytest.raises(ValueError, match="built-in"):
        unregister_provider("pixabay")
    assert "acme-audio" not in PROVIDERS


def _cli() -> Any:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "music_import.py"
    spec = importlib.util.spec_from_file_location("music_import_cli", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


def test_example_manifest_rows_validate(settings: Any) -> None:
    from pathlib import Path

    cli = _cli()
    example = Path(__file__).resolve().parents[1] / "docs" / "music-import-manifest.example.json"
    rows = cli.parse_manifest(example)
    assert [r.file for r in rows] == [
        "EXAMPLE-placeholder-track-one.mp3",
        "EXAMPLE-placeholder-track-two.wav",
    ]
    inbox = settings.DATA_ROOT / "music" / "inbox"
    inbox.mkdir(parents=True)
    for r in rows:
        assert cli.check_row(settings, r)[1].startswith("inbox_file_not_found")
        (inbox / r.file).write_bytes(b"x")
        meta, reason = cli.check_row(settings, r)
        assert reason is None and meta.licence_status == "allowed"


def test_csv_manifest_parsing(tmp_path: Any, settings: Any) -> None:
    cli = _cli()
    p = tmp_path / "m.csv"
    p.write_text(
        "file,title,artist,provider,rights_confirmed,moods,bpm,licence_evidence.reference\n"
        "a.wav,T,A,manual,yes,calm; warm,96,INV-1\n"
        "b.wav,T2,A2,manual,no,,,\n"
    )
    rows = cli.parse_manifest(p)
    assert rows[0].data == {
        "title": "T",
        "artist": "A",
        "provider": "manual",
        "rights_confirmed": True,
        "moods": ["calm", "warm"],
        "bpm": 96.0,
        "licence_evidence": {"reference": "INV-1"},
    }
    meta, reason = cli.check_row(settings, rows[1])
    assert meta is None and reason.startswith("rights_not_confirmed")
    bad = tmp_path / "bad.json"
    bad.write_text('[{"title": "no file"}]')
    with pytest.raises(cli.ManifestError):
        cli.parse_manifest(bad)
