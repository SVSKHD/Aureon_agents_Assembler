# 41 — Identity contract for agents and devices (Phase 2)

Aureon is the identity and authorization authority for the orchestrator. It does **not** add a
second login system. People keep signing in with their existing SPASTA/Aureon session (Argon2id
password, cookie, CSRF). Aureon then mints short-lived, audience-bound tokens for agents such as
Freefall. Freefall verifies those tokens against Aureon's JWKS and never sees a password.

Implementation: `app/orchestrator/` (`tokens.py`, `scopes.py`, `revocation.py`, `identity.py`) and
`app/api/v1/orchestrator.py`. Tests: `tests/test_orchestrator_tokens.py`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ORCH_SIGNING_KEY` | unset | PKCS#8 PEM, **Ed25519**, unencrypted. Unset = identity off (503, empty JWKS). Secret: keep it out of logs and images. |
| `ORCH_TOKEN_ISSUER` | `""` | The issuer URL, e.g. `https://api.spasta.online/api/v1/orchestrator`. Required (http or https) when the key is set; startup refuses otherwise. A trailing slash is removed. |
| `ORCH_ACCESS_TOKEN_TTL_SECONDS` | `900` | Default lifetime of a minted token. Range 60–3600. |
| `ORCH_CLOCK_LEEWAY_SECONDS` | `30` | Allowed clock skew on `exp`, `nbf` and `iat`. Range 0–120. |
| `REDIS_URL` | existing | Revocation and replay state. Without Redis (tests only), an in-process store is used. |

Generate a key once, outside the repository:

```bash
openssl genpkey -algorithm ed25519 -out orch-signing.pem   # store as ORCH_SIGNING_KEY (multi-line in the secret store)
```

## The token

**Header**

```json
{"alg": "EdDSA", "typ": "JWT", "kid": "<24 hex chars: SHA-256 of the raw public key>"}
```

**Claims**

| Claim | Value | Verifier must check |
|---|---|---|
| `iss` | the configured issuer URL, exactly | equals the pinned issuer |
| `sub` | `user:<uuid>` for a person, `svc:<name>` for a service identity that Aureon itself mints | present |
| `aud` | `aureon` or `freefall` (see Audiences) | equals its own audience |
| `scope` | space-separated scope names | every name is known; only needed scopes present |
| `typ` | `access` | equals `access` (refresh and other types are refused) |
| `iat`, `nbf` | issue time (integer seconds) | not before `nbf` (with leeway) |
| `exp` | `iat` + lifetime, at most `iat` + 3600 | not expired (with leeway) |
| `jti` | 16 random bytes, base64url | unique; single-use where the verifier keeps a replay guard |
| `dev` | optional device ID (≤ 64 characters) | when the call is device-scoped |
| `sid` | optional Aureon session ID | informational |

**Signature:** Ed25519 over the JWS signing input. `none`, HMAC and RSA are refused.

## Audiences and scopes

Audiences: `aureon` (this API) and `freefall` (the Freefall agent). A token is valid for exactly
one audience. Future external agents register their own audience when they are added to the
registry (Phase 3).

| Scope | Who may request it | Used for |
|---|---|---|
| `agents:read` | any signed-in user | list agents and their health |
| `freefall:read` | admin | health, capabilities, devices, sessions, tasks, events |
| `freefall:devices:manage` | admin | approve pairing, revoke devices |
| `freefall:sessions:manage` | admin | create, authorize and stop sessions |
| `freefall:tasks:manage` | admin | submit and cancel tasks |
| `freefall:emergency_stop` | admin | stop every listed session |

Least privilege: a token carries only the scopes its single operation needs. The Freefall adapter
mints one token per operation (see docs/42).

## Issuance and revocation endpoints

| Method | Path | Who | Result |
|---|---|---|---|
| GET | `/api/v1/orchestrator/jwks` | public | `{"keys": [...]}`, public keys only. Cached 300 s. |
| POST | `/api/v1/orchestrator/tokens` | signed-in user, CSRF | `201` `{access_token, token_type, expires_in, audience, scope, jti}`. Refused with `403 scope_not_allowed` if a scope is above the user's role. Audited as `orchestrator_token_issued` (the token is never stored). |
| POST | `/api/v1/orchestrator/tokens/revoke` | user, CSRF | `204`. `{"subject": "user:<own id>"}` for yourself; `{"jti": "…"}` or any subject for admins. Audited as `orchestrator_token_revoked`. |
| GET | `/api/v1/orchestrator/whoami` | bearer token, `aud=aureon` | the verified principal. Any valid token, no scope needed. |

All write endpoints answer `503` while the identity is off. Response bodies never echo a token
except the one `201` that minted it, and that response is `Cache-Control: no-store`.

## Verification rules (what every verifier does)

1. Parse the header. `alg` must be `EdDSA`. `kid` must be in the verifier's key set; an unknown
   `kid` is refused. Keys are fetched from `{issuer}/jwks` and cached by `kid`.
2. Verify the signature, then `iss`, `aud`, `exp`, `nbf`, `iat`, `sub`, `jti` (all required).
3. `typ` must be `access`. Every scope name must be known.
4. Check revocation by `jti`, then the subject cutoff: a token is revoked if its `iat` is at or
   before the subject's cutoff.
5. **Fail closed.** If the revocation store cannot be read, refuse the token
   (`revocation_unavailable`).
6. For one-use assertions, call the replay guard (`consume_once`) with the `jti` and keep the key
   until the token has expired.

Refusal reasons are stable strings: `malformed`, `bad_algorithm`, `unknown_key`,
`invalid_signature`, `expired`, `wrong_audience`, `wrong_issuer`, `wrong_type`, `unknown_scope`,
`revoked`, `revocation_unavailable`.

## Revocation and replay

- **Revoke one token:** store its `jti` until its maximum possible expiry (`iat` + 1 h + leeway).
- **Revoke a subject:** store a cutoff `now`. Every token with `iat <= cutoff` is refused. A token
  issued in the same second as the revocation is also refused, which errs on the safe side.
- **Replay:** `consume_once(namespace, key, ttl)` uses Redis `SET NX EX`. The first call succeeds,
  later calls fail.
- Revocation keys expire with Redis TTLs, so the store never grows without bound.

## Limits and what is not done

- **No refresh tokens yet.** The brief asks for access and refresh tokens. The current design
  re-mints an access token from the signed-in session (`POST /tokens`), so a refresh token adds
  nothing until a long-lived client needs one without a browser session. The verifier already
  refuses any `typ` other than `access`, so adding refresh tokens will not weaken it.
- **Access tokens cannot be recalled before they expire** unless their `jti` or subject is revoked.
  The TTL is short (15 minutes by default) to bound this.
- **User session logout does not revoke minted tokens automatically.** A user who signs out should
  also call `tokens/revoke` for their subject. Wiring that into logout is a follow-up.
- **Key rotation:** the identity holds one signing key today. Rotation means publishing the new
  key in the JWKS before it starts signing, then retiring the old key after its last token has
  expired. The code structure allows this; the configuration does not yet support two keys.
- **OIDC:** Aureon is not an OIDC provider. There is no discovery document, no authorization-code
  flow and no ID token. SPASTA users still authenticate with the existing session. If SPASTA later
  needs an external IdP, that is a separate decision.
- **Service-to-service tokens** (`sub = svc:…`) are minted by Aureon for its own outbound calls.
  The Freefall adapter uses `sub = svc:aureon-orchestrator`, so no static shared secret is needed.
  Services never mint tokens for each other.
- **Audit:** issuance and revocation are written to `core.audit_events` with the `jti`, audience,
  scopes and actor. The token value is never written.
