"""Publishing tokens, encrypted with the settings key (SETTINGS_MASTER_KEY, rotated by
`python -m app.workers.settings_key rotate` together with the runtime settings).

The sealed text names the brand, platform and account it was issued for. A ciphertext copied to
another row is refused, so no brand can publish with another brand's token.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from cryptography.fernet import InvalidToken

from app.models.studio import StudioSocialAccount
from app.services.app_settings import Cipher
from app.studio.errors import StudioError


@dataclass(frozen=True, slots=True, repr=False)
class Tokens:
    access_token: str
    refresh_token: str | None = None


def _bound_to(a: StudioSocialAccount) -> dict[str, str]:
    return {"brand": a.brand_id, "platform": a.platform, "external_id": a.external_id}


def seal(cipher: Cipher, account: StudioSocialAccount, tokens: Tokens) -> str:
    return cipher.encrypt(
        json.dumps(
            {**_bound_to(account), "access": tokens.access_token, "refresh": tokens.refresh_token}
        )
    )


def unseal(cipher: Cipher | None, account: StudioSocialAccount) -> Tokens:
    if cipher is None:
        raise StudioError(503, "settings_key_missing", "SETTINGS_MASTER_KEY is not set.")
    if account.status != "connected" or not account.credentials_encrypted:
        raise StudioError(409, "reconnect_required", f"Reconnect {account.username} first.")
    try:
        doc = json.loads(cipher.decrypt(account.credentials_encrypted))
    except (InvalidToken, ValueError):
        raise StudioError(
            409, "reconnect_required", "The stored login cannot be read; reconnect the account."
        ) from None
    if any(doc.get(k) != v for k, v in _bound_to(account).items()):
        raise StudioError(409, "credentials_mismatch", "The stored login is for another account.")
    return Tokens(doc["access"], doc.get("refresh"))
