"""Freefall adapter: a typed client for the proposed Freefall API (docs/43-freefall-adapter.md).

Freefall is a separately deployed service. This module talks to it over HTTP at FREEFALL_BASE_URL
and nothing else. It never imports Freefall code.

Authentication: every call carries a fresh Aureon-issued token (app/orchestrator/tokens.py) with
audience `freefall`, the one scope that operation needs, and a 120-second lifetime. Operations on
behalf of a signed-in person carry `sub = user:<id>` and `act.sub = svc:aureon-orchestrator`, so
Freefall can see both who asked and which service acted. There is no shared static secret.

Errors: a Freefall error body `{"error": {"code", "message"}}` becomes `FreefallError(code)`.
A connection problem becomes `unreachable`, a timeout `timeout`, an unexpected body
`bad_response`. Error text never includes the URL.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from app.orchestrator import tokens
from app.orchestrator.identity import Identity

SERVICE_SUBJECT = "svc:aureon-orchestrator"
TOKEN_LIFETIME_SECONDS = 120
EVENT_SCHEMA = "aureon.freefall.event/v1"

# (scopes, subject) -> compact token. Injected so tests and the mock can use a fixed issuer.
TokenMinter = Callable[[frozenset[str], str | None], str]


class FreefallError(Exception):
    """Freefall refused, could not be reached, or answered something unexpected."""

    def __init__(self, code: str, status: int | None = None, message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = message


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """One structured event from `GET /v1/tasks/{id}/events`."""

    seq: int
    type: str
    data: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"schema": EVENT_SCHEMA, "seq": self.seq, "type": self.type, "data": self.data}


def identity_minter(identity: Identity, audience: str = "freefall") -> TokenMinter:
    def mint(scopes: frozenset[str], subject: str | None) -> str:
        token, _ = tokens.issue(
            identity.signing,
            issuer=identity.issuer,
            subject=subject or SERVICE_SUBJECT,
            audience=audience,
            scopes=sorted(scopes),
            ttl_seconds=TOKEN_LIFETIME_SECONDS,
            actor=SERVICE_SUBJECT if subject else None,
        )
        return token

    return mint


def parse_sse(lines: Iterable[str]) -> Iterable[TaskEvent]:
    """Parse text/event-stream lines into TaskEvents. Comments and unknown fields are ignored."""
    event_name = "message"
    data_lines: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield _event(event_name, "\n".join(data_lines))
            event_name, data_lines = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event_name = value or "message"
        elif field == "data":
            data_lines.append(value)
    if data_lines:
        yield _event(event_name, "\n".join(data_lines))


def _event(name: str, data: str) -> TaskEvent:
    try:
        body = json.loads(data)
    except json.JSONDecodeError as exc:
        raise FreefallError("bad_response", message="event data is not JSON") from exc
    if not isinstance(body, dict) or not isinstance(body.get("seq"), int):
        raise FreefallError("bad_response", message="event has no integer seq")
    return TaskEvent(seq=body["seq"], type=str(body.get("type", name)), data=body.get("data", {}))


class FreefallClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        mint: TokenMinter,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("FREEFALL_BASE_URL must be an http(s) URL")
        self._http = http
        self._base = base_url.rstrip("/")
        self._mint = mint
        self._timeout = timeout_seconds

    # --- transport ----------------------------------------------------------------------------

    async def _send(
        self,
        method: str,
        path: str,
        *,
        scope: str | None,
        on_behalf_of: str | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        req_headers = dict(headers or {})
        if scope is not None:
            token = self._mint(frozenset({scope}), f"user:{on_behalf_of}" if on_behalf_of else None)
            req_headers["Authorization"] = f"Bearer {token}"
        try:
            response = await self._http.request(
                method,
                self._base + path,
                json=body,
                headers=req_headers,
                timeout=self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise FreefallError("timeout") from exc
        except httpx.HTTPError as exc:
            raise FreefallError("unreachable") from exc
        if response.status_code >= 400:
            code, message = "http_error", ""
            try:
                err = response.json().get("error", {})
                code = str(err.get("code", code))
                message = str(err.get("message", ""))[:300]
            except (ValueError, AttributeError):
                pass
            raise FreefallError(code, response.status_code, message)
        return response

    async def _json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        response = await self._send(*args, **kwargs)
        try:
            body = response.json()
        except ValueError as exc:
            raise FreefallError("bad_response", response.status_code) from exc
        if not isinstance(body, dict):
            raise FreefallError("bad_response", response.status_code, "expected a JSON object")
        return body

    # --- health and discovery (no person) ----------------------------------------------------

    async def health(self) -> dict[str, Any]:
        return await self._json("GET", "/v1/health", scope=None)

    async def capabilities(self, *, on_behalf_of: str | None = None) -> dict[str, Any]:
        return await self._json(
            "GET", "/v1/capabilities", scope="freefall:read", on_behalf_of=on_behalf_of
        )

    # --- devices ------------------------------------------------------------------------------

    async def list_devices(self, *, on_behalf_of: str | None = None) -> dict[str, Any]:
        return await self._json(
            "GET", "/v1/devices", scope="freefall:read", on_behalf_of=on_behalf_of
        )

    async def approve_pairing(
        self, pairing_code: str, *, user_id: str, on_behalf_of: str | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/v1/devices/pairing/approve",
            scope="freefall:devices:manage",
            on_behalf_of=on_behalf_of or user_id,
            body={"pairing_code": pairing_code, "user_id": user_id},
        )

    async def revoke_device(self, device_id: str, *, on_behalf_of: str | None = None) -> None:
        await self._send(
            "DELETE",
            f"/v1/devices/{_seg(device_id)}",
            scope="freefall:devices:manage",
            on_behalf_of=on_behalf_of,
        )

    # --- sessions -----------------------------------------------------------------------------

    async def create_session(
        self, device_id: str, *, mode: str, on_behalf_of: str | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/v1/sessions",
            scope="freefall:sessions:manage",
            on_behalf_of=on_behalf_of,
            body={"device_id": device_id, "mode": mode},
        )

    async def get_session(
        self, session_id: str, *, on_behalf_of: str | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "GET",
            f"/v1/sessions/{_seg(session_id)}",
            scope="freefall:read",
            on_behalf_of=on_behalf_of,
        )

    async def authorize_session(
        self,
        session_id: str,
        *,
        duration_seconds: int,
        scopes: list[str],
        on_behalf_of: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/v1/sessions/{_seg(session_id)}/authorize",
            scope="freefall:sessions:manage",
            on_behalf_of=on_behalf_of,
            body={"duration_seconds": duration_seconds, "scopes": scopes},
        )

    async def stop_session(
        self, session_id: str, *, reason: str, on_behalf_of: str | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/v1/sessions/{_seg(session_id)}/stop",
            scope="freefall:sessions:manage",
            on_behalf_of=on_behalf_of,
            body={"reason": reason},
        )

    # --- tasks --------------------------------------------------------------------------------

    async def submit_task(
        self,
        session_id: str,
        *,
        instruction: str,
        background: bool,
        idempotency_key: str,
        on_behalf_of: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/v1/tasks",
            scope="freefall:tasks:manage",
            on_behalf_of=on_behalf_of,
            body={"session_id": session_id, "instruction": instruction, "background": background},
            headers={"Idempotency-Key": idempotency_key},
        )

    async def get_task(self, task_id: str, *, on_behalf_of: str | None = None) -> dict[str, Any]:
        return await self._json(
            "GET", f"/v1/tasks/{_seg(task_id)}", scope="freefall:read", on_behalf_of=on_behalf_of
        )

    async def cancel_task(self, task_id: str, *, on_behalf_of: str | None = None) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/v1/tasks/{_seg(task_id)}/cancel",
            scope="freefall:tasks:manage",
            on_behalf_of=on_behalf_of,
        )

    async def stream_task_events(
        self, task_id: str, *, on_behalf_of: str | None = None
    ) -> AsyncIterator[TaskEvent]:
        """Yield events as Freefall sends them, until it closes the stream."""
        token = self._mint(
            frozenset({"freefall:read"}), f"user:{on_behalf_of}" if on_behalf_of else None
        )
        url = f"{self._base}/v1/tasks/{_seg(task_id)}/events"
        try:
            async with self._http.stream(
                "GET",
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
                timeout=None,
            ) as response:
                if response.status_code >= 400:
                    raise FreefallError("http_error", response.status_code)
                async for event in _aiter_events(response):
                    yield event
        except httpx.TimeoutException as exc:
            raise FreefallError("timeout") from exc
        except httpx.HTTPError as exc:
            raise FreefallError("unreachable") from exc


async def _aiter_events(response: httpx.Response) -> AsyncIterator[TaskEvent]:
    buffer: list[str] = []
    async for line in response.aiter_lines():
        buffer.append(line)
        if line == "":
            for event in parse_sse(buffer):
                yield event
            buffer = []
    if buffer:
        for event in parse_sse(buffer):
            yield event


def _seg(value: str) -> str:
    """A path segment from an ID: refuses anything that could change the path."""
    if (
        not value
        or value in (".", "..")
        or any(c in value for c in "/?#\\")
        or value.strip() != value
    ):
        raise FreefallError("invalid_id")
    return value
