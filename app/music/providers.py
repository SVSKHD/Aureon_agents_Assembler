"""Music providers (Pixabay Music, Mixkit, manual uploads, future ones) and the licence rules.

Safety rules:
- No provider is downloaded from automatically. `api_download` is False for every built-in
  provider: an administrator downloads a track on the provider's own site, under its licence,
  and imports it (inbox or upload) together with the licence evidence.
- The licence terms of Pixabay and Mixkit could not be verified from this environment. Nothing
  here asserts what those licences allow; `licence_url` only says where an administrator reads
  them, and each track carries its own recorded evidence.
- Commercial use is refused by default. `licence_problems` applies the same ordered rules as
  `app.orchestrator.sound.commercial_use` (prohibited, not established, expired, no evidence),
  plus the track-level `commercial_use` flag and rights confirmation for manual uploads.

Adding a provider: add one `ProviderSpec` entry to `_BUILTIN` below (its id must match
`app.schemas.music.PROVIDER_RE`), or call `register_provider()` at start-up from a deployment
module. Nothing else needs to change: ingest, filters and licence checks read this registry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app.music.contracts import MusicError
from app.schemas.music import PROVIDER_RE

if TYPE_CHECKING:
    from app.models.music import MusicTrack
    from app.schemas.music import TrackMetadataIn


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    id: str
    label: str
    licence_name: str
    licence_url: str | None
    # True only for a provider with an official API we are permitted to download through.
    api_download: bool
    # Hosts a URL import from this provider may use; empty = governed by MUSIC_IMPORT_HOSTS.
    import_hosts: tuple[str, ...]
    # The uploader must confirm they hold the rights (recorded as rights_confirmed_by).
    requires_rights_confirmation: bool
    notes: str


_UNVERIFIED = (
    "Admin-managed import only: download the track on the provider's site under its licence "
    "and import it with evidence. The licence terms could not be verified automatically; an "
    "administrator must check them and record evidence per track (licence page URL, capture "
    "date, optional SHA-256 of a saved copy)."
)

_BUILTIN: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="pixabay",
        label="Pixabay Music",
        licence_name="Pixabay Content License",
        licence_url="https://pixabay.com/service/license-summary/",
        api_download=False,
        import_hosts=(),
        requires_rights_confirmation=False,
        notes=_UNVERIFIED,
    ),
    ProviderSpec(
        id="mixkit",
        label="Mixkit",
        licence_name="Mixkit License",
        licence_url="https://mixkit.co/license/",
        api_download=False,
        import_hosts=(),
        requires_rights_confirmation=False,
        notes=_UNVERIFIED,
    ),
    ProviderSpec(
        id="manual",
        label="Manual upload",
        licence_name="Licence recorded per track",
        licence_url=None,
        api_download=False,
        import_hosts=(),
        requires_rights_confirmation=True,
        notes=(
            "Licensed audio uploaded by an administrator or a client. The uploader confirms "
            "they hold the rights; record the licence document or contract reference."
        ),
    ),
)

_REGISTRY: dict[str, ProviderSpec] = {p.id: p for p in _BUILTIN}
PROVIDERS: Mapping[str, ProviderSpec] = MappingProxyType(_REGISTRY)


def register_provider(spec: ProviderSpec, *, replace: bool = False) -> None:
    """Add a provider at start-up. Refuses bad ids and silent replacement of an existing one."""
    if not PROVIDER_RE.match(spec.id):
        raise ValueError(f"bad provider id {spec.id!r}")
    if spec.id in _REGISTRY and not replace:
        raise ValueError(f"provider {spec.id!r} is already registered")
    _REGISTRY[spec.id] = spec


def unregister_provider(provider_id: str) -> None:
    """For tests: remove a provider that was registered at runtime (built-ins stay)."""
    if provider_id in {p.id for p in _BUILTIN}:
        raise ValueError("built-in providers cannot be removed")
    _REGISTRY.pop(provider_id, None)


def get_provider(provider_id: str) -> ProviderSpec:
    spec = _REGISTRY.get(provider_id)
    if spec is None:
        raise MusicError("unknown_provider", f"unknown music provider {provider_id!r}", 422)
    return spec


def rights_providers() -> tuple[str, ...]:
    """Ids of providers whose tracks need rights_confirmed_by (SQL filters use this)."""
    return tuple(p.id for p in _REGISTRY.values() if p.requires_rights_confirmation)


# --- licence rules ---------------------------------------------------------------------------
# Problem strings start with a stable "code:" prefix; the text after it is for people.

P_UNKNOWN_PROVIDER = "unknown_provider"
P_PROHIBITED = "licence_prohibited"
P_NOT_ESTABLISHED = "licence_not_established"
P_EXPIRED = "licence_expired"
P_NO_EVIDENCE = "no_licence_evidence"
P_NOT_COMMERCIAL = "commercial_use_not_allowed"
P_RIGHTS = "rights_not_confirmed"
P_COMMERCIAL_WITHOUT_LICENCE = "commercial_use_without_licence"


def _text(evidence: Mapping[str, Any] | None, key: str) -> str:
    v = (evidence or {}).get(key)
    return v.strip() if isinstance(v, str) else ""


def has_evidence(evidence: Mapping[str, Any] | None) -> bool:
    """A licence document URL or a reference (invoice, contract, licence id) is recorded."""
    return bool(_text(evidence, "document_url") or _text(evidence, "reference"))


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def licence_problems(track: MusicTrack, now: datetime | None = None) -> list[str]:
    """Every reason this track may not be used commercially; [] = eligible. Default: refused."""
    now = _aware(now or datetime.now(UTC))
    problems: list[str] = []
    spec = _REGISTRY.get(track.provider)
    if spec is None:
        problems.append(f"{P_UNKNOWN_PROVIDER}: provider {track.provider!r} is not registered")
    if track.licence_status == "prohibited":
        problems.append(f"{P_PROHIBITED}: licence prohibits commercial use")
    elif track.licence_status != "allowed":
        problems.append(
            f"{P_NOT_ESTABLISHED}: commercial use is not established by the licence record"
        )
    if track.licence_expires_at is not None and _aware(track.licence_expires_at) <= now:
        problems.append(f"{P_EXPIRED}: licence has expired")
    if not has_evidence(track.licence_evidence):
        problems.append(f"{P_NO_EVIDENCE}: no licence evidence is recorded")
    if not track.commercial_use:
        problems.append(f"{P_NOT_COMMERCIAL}: the track record does not allow commercial use")
    if (
        spec is not None
        and spec.requires_rights_confirmation
        and not _text(track.licence_evidence, "rights_confirmed_by")
    ):
        problems.append(f"{P_RIGHTS}: uploader has not confirmed they hold the rights")
    return problems


def eligible_for_commercial_use(track: MusicTrack, now: datetime | None = None) -> bool:
    return not licence_problems(track, now)


def licence_record_problems(
    licence_status: str, evidence: Mapping[str, Any] | None, commercial_use: bool
) -> list[str]:
    """Contradictions in a licence record that refuse a write (ingest or update)."""
    problems: list[str] = []
    if licence_status == "allowed" and not has_evidence(evidence):
        problems.append(
            f"{P_NO_EVIDENCE}: licence_status 'allowed' needs licence_evidence.document_url "
            "or licence_evidence.reference"
        )
    if commercial_use and licence_status != "allowed":
        problems.append(
            f"{P_COMMERCIAL_WITHOUT_LICENCE}: commercial_use true needs licence_status 'allowed'"
        )
    return problems


def validate_metadata(meta: TrackMetadataIn) -> list[str]:
    """Problems that refuse an ingest outright; [] = the metadata may be stored."""
    problems: list[str] = []
    spec = _REGISTRY.get(meta.provider)
    if spec is None:
        problems.append(f"{P_UNKNOWN_PROVIDER}: provider {meta.provider!r} is not registered")
    elif spec.requires_rights_confirmation and not meta.rights_confirmed:
        problems.append(
            f"{P_RIGHTS}: provider {meta.provider!r} needs rights_confirmed true "
            "(the uploader holds the rights to this audio)"
        )
    problems += licence_record_problems(
        meta.licence_status,
        meta.licence_evidence.model_dump(exclude_none=True),
        meta.commercial_use,
    )
    return problems
