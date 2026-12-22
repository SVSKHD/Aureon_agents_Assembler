"""Aureon AI (docs/26-ai-providers.md, docs/48-ai-workspace-api.md). Every route needs a
signed-in session; every unsafe one CSRF; everything is owner-scoped (another user's id is 404).

GET  /api/ai/providers                  providers, their priced models, transcription
POST /api/ai/chat                       stream one turn (SSE); CSRF; rate-limited per user
POST /api/ai/chat/{turn_id}/cancel      stop a running turn (CSRF)
GET  /api/ai/conversations              the caller's conversations (search, archived filter)
GET  /api/ai/conversations/{id}         one conversation's readable messages
PATCH/DELETE /api/ai/conversations/{id} rename, archive, set the model; delete (CSRF)
POST /api/ai/conversations/{id}/fork    copy the history up to a message (CSRF)
POST /api/ai/correct, /api/ai/extract   fast-model correction / task+note extraction (CSRF,
                                        rate-limited; nothing is written)
GET  /api/ai/approvals?status=pending   write requests from the agents (admin)
POST /api/ai/approvals/{id}             {action: approve|reject, password?} (admin + CSRF;
                                        approve also needs the admin's password). On approve
                                        the backend executes the action, never Claude.
GET  /api/ai/usage                      month-to-date spend, total and per budget (admin)

SSE events on /chat: `meta` {conversation_id, agent, turn_id, provider, model}, `text` {delta},
`tool` {name, status, id, summary, latency_ms} (status `running` when a tool starts),
`approval` {id, action, summary}, `suggestion` {kind, fields}, `done` {conversation_id,
message_id, cost_usd, steps, stop_reason, approvals, text, provider, model, input_tokens,
output_tokens, latency_ms}, `cancelled` {conversation_id, message_id, text}, `error` {code,
message}. A `: ping` comment is sent while idle. The turn finishes and is saved even if the
client disconnects; only the cancel route stops it.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import func, select

from app.agents.registry import CLAUDE
from app.ai import approvals, assist, chat
from app.ai import providers as ai_providers
from app.ai.agents import CHAT_AGENTS, AgentName
from app.ai.budget import IST, month_start, next_month_start
from app.ai.gateway import ClaudeGateway, GatewayError
from app.ai.providers.base import HttpTextProvider
from app.ai.tools import default_registry
from app.ai.tools.registry import ToolContext
from app.ai.turns import TURNS
from app.ai.workspace import WorkspaceIn
from app.ai.workspace import render as workspace_text
from app.api.ui import ui_module
from app.auth.deps import AdminRequired, CsrfProtected, Current, DbSession, SettingsDep
from app.auth.security import verify_password
from app.core.logging import get_logger
from app.models.ai import Approval, Conversation, Message, Usage
from app.models.auth import ROLE_ADMIN
from app.schemas.common import Page
from app.services import audit, interactive
from app.services import chat_attachments as files
from app.services.health import check_data_root

UI_MODULE = ui_module("chat", label="AI chat", group="ai", icon="message-square", order=40)
router = APIRouter(prefix="/ai", tags=["ai"])
log = get_logger("api.ai")
PING_SECONDS = 15.0
_RUNNING: set[asyncio.Task[Any]] = set()


def _gateway(request: Request) -> ClaudeGateway:
    if getattr(request.app.state, "agent_paused", {}).get(CLAUDE.id):
        raise HTTPException(
            503, {"code": "ai_paused", "message": "the claude agent is paused by an admin"}
        )
    gw: ClaudeGateway | None = getattr(request.app.state, "ai", None)
    if gw is None or not gw.configured:
        raise HTTPException(
            503, {"code": "ai_not_configured", "message": "ANTHROPIC_API_KEY is not set"}
        )
    return gw


def _err(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code, {"code": code, "message": message})


def _others(request: Request) -> dict[str, HttpTextProvider]:
    found: dict[str, HttpTextProvider] = getattr(request.app.state, "ai_providers", {}) or {}
    return found


def _claude(request: Request) -> ClaudeGateway | None:
    gw: ClaudeGateway | None = getattr(request.app.state, "ai", None)
    return gw


def _text_provider(request: Request, provider: str) -> HttpTextProvider:
    gw = _others(request).get(provider)
    if gw is None or not gw.configured:
        key = gw.key_setting if gw is not None else "the API key"
        raise _err(503, "provider_not_configured", f"{key} is not set")
    return gw


async def _rate_limit(
    request: Request, user_id: uuid.UUID, per_minute: int, bucket: str = "ai"
) -> None:
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        return
    key = f"rl:{bucket}:{user_id}:{int(datetime.now(UTC).timestamp()) // 60}"
    try:
        n = await redis.incr(key)
        if n == 1:
            await redis.expire(key, 70)
    except Exception as exc:  # pragma: no cover - fail open on a Redis outage
        log.warning("ai_rate_limit_unavailable", error=type(exc).__name__)
        return
    if n > per_minute:
        raise HTTPException(429, {"code": "rate_limited", "message": "too many AI requests"})


rate_limit = _rate_limit  # per-user, per-minute buckets in Redis (also used by /v1/voice)


# --- chat -------------------------------------------------------------------------------


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID | None = None
    message: str = Field(min_length=1, max_length=20_000)
    agent: Literal["investments", "business", "general"] | None = None
    # The user's open todos, tasks, reminders and note titles, from the app (read-only
    # context; the backend has no access to the workspace itself). app/ai/workspace.py.
    workspace: WorkspaceIn | None = None
    # Files uploaded with POST /attachments (photos, PDFs, spreadsheets), at most
    # AI_ATTACHMENTS_PER_MESSAGE; only the caller's own. Claude only.
    attachments: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    # docs/48: unset = the conversation's provider (Claude for a new one). Gemini and OpenAI
    # answer text only: no tools, no attachments.
    provider: ai_providers.ProviderId | None = None
    # Must be listed by GET /providers for that provider; unset = the conversation's model
    # (Claude: AI_MODEL_MAIN for a new conversation).
    model: str | None = Field(default=None, min_length=1, max_length=128)
    # "none" offers no tools (Compare mode: no duplicate writes).
    tools: Literal["auto", "none"] = "auto"
    # Client-generated; used by POST /chat/{turn_id}/cancel. A repeat is 409 duplicate_turn.
    turn_id: uuid.UUID | None = None


class ChatAttachmentOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: Literal["image", "pdf", "table"]
    media_type: str
    size: int
    pages: int | None = None
    rows: int | None = None


@router.post(
    "/attachments",
    response_model=ChatAttachmentOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {}, 413: {}, 415: {}, 422: {}, 503: {}},
)
async def upload_attachment(
    current: CsrfProtected,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
) -> ChatAttachmentOut:
    """Attach a photo (PNG, JPEG, WebP, GIF, 5 MB), a PDF or a spreadsheet (.xlsx, CSV,
    TSV) to the next chat message: send the returned id in `attachments`. The type is read
    from the file's bytes. A spreadsheet is converted to a text table here; images and PDFs
    reach Claude as they are (they cannot be redacted)."""
    try:
        await asyncio.to_thread(check_data_root, settings)
    except RuntimeError as exc:
        detail = {"code": "storage_unavailable", "message": "attachment storage is not mounted"}
        raise HTTPException(503, detail) from exc
    try:
        data = await files.read_upload(file, settings.AI_ATTACHMENT_MAX_BYTES)
        att = await asyncio.to_thread(files.save, settings, current.user.id, file.filename, data)
    except files.AttachmentError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from exc
    log.info("ai_attachment_saved", kind=att.kind, size=att.size)
    return ChatAttachmentOut(
        id=att.id, name=att.name, kind=att.kind, media_type=att.media_type, size=att.size,
        pages=att.pages, rows=att.rows,
    )  # fmt: skip


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def _pick_model(
    request: Request,
    settings: Any,
    provider: str,
    asked: str | None,
    existing: Conversation | None,
) -> str:
    """The model for this turn: the one asked for (it must be offered by /providers), else the
    conversation's own (while it is priced), else Claude's AI_MODEL_MAIN."""
    if asked is not None:
        ok = await ai_providers.model_available(
            provider, asked, settings, _claude(request), _others(request)
        )
        if not ok:
            raise _err(422, "model_not_available", "that model is not offered for this provider")
        return asked
    if (
        existing is not None
        and ai_providers.effective_provider(existing.provider) == provider
        and existing.provider not in ai_providers.LEGACY
        and settings.model_price(provider, existing.model) is not None
    ):
        return existing.model
    if provider == "anthropic":
        model: str = settings.AI_MODEL_MAIN
        return model
    raise _err(422, "model_not_available", "choose a model listed by /api/ai/providers")


@router.post(
    "/chat",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}},
        404: {},
        409: {},
        422: {},
        429: {},
        503: {},
    },
)
async def chat_turn(
    body: ChatIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
) -> StreamingResponse:
    existing: Conversation | None = None
    if body.conversation_id is not None:
        try:
            existing = await chat.get_conversation(db, current.user.id, body.conversation_id)
        except chat.ConversationNotFound as exc:
            raise HTTPException(404, {"code": exc.code, "message": str(exc)}) from None
    provider: ai_providers.ProviderId = body.provider or "anthropic"
    if existing is not None:
        own = ai_providers.effective_provider(existing.provider)
        if body.provider is not None and body.provider != own:
            raise _err(409, "provider_mismatch", "this conversation uses another provider")
        provider = own
    gateway: ClaudeGateway | None = None
    text_gw: HttpTextProvider | None = None
    if provider == "anthropic":
        gateway = _gateway(request)
    else:
        text_gw = _text_provider(request, provider)
        if body.attachments:
            raise _err(422, "attachments_not_supported", "only Claude reads attachments for now")
    await _rate_limit(request, current.user.id, settings.AI_CHAT_REQUESTS_PER_MINUTE)
    if len(body.attachments) > settings.AI_ATTACHMENTS_PER_MESSAGE:
        raise HTTPException(
            422,
            {"code": "too_many_attachments",
             "message": f"at most {settings.AI_ATTACHMENTS_PER_MESSAGE} files per message"},
        )  # fmt: skip
    refs: list[dict[str, Any]] = []
    for att_id in dict.fromkeys(body.attachments):
        found = await asyncio.to_thread(files.load, settings, current.user.id, att_id)
        if found is None:  # missing, expired, or another user's
            raise HTTPException(
                404, {"code": "attachment_not_found", "message": "an attached file is gone"}
            )
        refs.append(files.reference(found))
    model = await _pick_model(request, settings, provider, body.model, existing)
    turn_id = body.turn_id or uuid.uuid4()
    state = request.app.state
    if not await TURNS.claim(getattr(state, "redis", None), turn_id, current.user.id):
        raise _err(409, "duplicate_turn", "this turn_id was already used")
    running = TURNS.start(turn_id, current.user.id)
    maker = state.sessionmaker
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
    streamed: list[str] = []

    async def emit(event: str, data: dict[str, Any]) -> None:
        if event == "text":
            streamed.append(str(data.get("delta", "")))
        await queue.put((event, data))

    async def work() -> None:
        token = await interactive.mark(state.redis, "chat", settings.AI_TIMEOUT_SECONDS * 4)
        t0 = time.monotonic()
        conv: Conversation | None = None
        agent: AgentName | None = body.agent
        context = (
            workspace_text(body.workspace, datetime.now(IST).date())
            if body.workspace is not None
            else None
        )
        try:
            if agent is None and existing is not None and existing.agent in CHAT_AGENTS:
                agent = existing.agent
            if agent is None:
                # Only Claude routes (and only when it would use its tools).
                agent = (
                    await chat.route(gateway, body.message, current.user.id)
                    if gateway is not None and body.tools == "auto"
                    else "general"
                )
            assert agent is not None
            conv, history = await chat.start(
                maker,
                user_id=current.user.id,
                conversation_id=body.conversation_id,
                agent=agent,
                title=body.message.strip().splitlines()[0][:80],
                model=model,
                provider=provider,
            )
            await emit(
                "meta",
                {"conversation_id": str(conv.id), "agent": agent, "turn_id": str(turn_id),
                 "provider": provider, "model": model},
            )  # fmt: skip
            if text_gw is not None:
                model_call = chat.text_turn(
                    text_gw,
                    maker,
                    settings,
                    conversation=conv,
                    history=history,
                    prompt=body.message,
                    model=model,
                    on_event=emit,
                    context=context,
                )
            else:
                assert gateway is not None
                ctx = ToolContext(
                    settings=settings,
                    maker=maker,
                    user_id=current.user.id,
                    is_admin=current.user.role.name == ROLE_ADMIN,
                    agent=agent,
                    conversation_id=conv.id,
                    redis=state.redis,
                    adapters=dict(getattr(state, "trading_adapters", {})),
                )
                model_call = chat.turn(
                    gateway,
                    default_registry(),
                    ctx,
                    conversation=conv,
                    history=history,
                    prompt=body.message,
                    agent=agent,
                    on_event=emit,
                    context=context,
                    attachments=refs,
                    model=model,
                    tools_enabled=body.tools == "auto",
                )
            inner = asyncio.create_task(model_call, name="ai-chat-model")
            running.task = inner
            if running.cancelled:  # stopped before the model was asked
                inner.cancel()
            try:
                res = await inner
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if not running.cancelled or (current_task and current_task.cancelling()):
                    raise
                partial = "".join(streamed)
                message_id = await chat.save_cancelled(
                    maker,
                    conversation=conv,
                    prompt=body.message,
                    partial=partial,
                    provider=provider,
                    model=model,
                    agent=agent,
                    context=context,
                    attachments=refs,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
                log.info("ai_chat_cancelled", provider=provider)
                await emit(
                    "cancelled",
                    {"conversation_id": str(conv.id), "message_id": message_id,
                     "text": partial.strip()},
                )  # fmt: skip
                return
            await emit(
                "done",
                {
                    "conversation_id": str(res.conversation_id),
                    "message_id": res.message_id,
                    "cost_usd": str(res.cost_usd),
                    "steps": res.steps,
                    "stop_reason": res.stop_reason,
                    "approvals": [str(a) for a in res.approvals],
                    # The whole answer once more: a client that missed text events
                    # (a proxy that drops them, a reconnect) still shows it.
                    "text": res.text,
                    "provider": res.provider,
                    "model": res.model,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                },
            )
        except (GatewayError, chat.ConversationError) as exc:
            await emit("error", {"code": exc.code, "message": str(exc)})
        except Exception as exc:
            log.error("ai_chat_failed", error=type(exc).__name__)
            await emit("error", {"code": "ai_error", "message": "the AI request failed"})
        finally:
            TURNS.finish(turn_id)
            await interactive.clear(state.redis, token)
            await queue.put(None)

    task = asyncio.create_task(work(), name="ai-chat-turn")
    _RUNNING.add(task)  # keeps running (and saving) if the client goes away
    task.add_done_callback(_RUNNING.discard)

    async def events() -> AsyncIterator[str]:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), PING_SECONDS)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            if item is None:
                return
            yield _sse(*item)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class CancelOut(BaseModel):
    cancelled: bool


@router.post(
    "/chat/{turn_id}/cancel",
    response_model=CancelOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses={404: {}},
)
async def cancel_turn(turn_id: uuid.UUID, current: CsrfProtected) -> CancelOut:
    """Stop the caller's running turn: the partial answer is saved with status `cancelled` and
    the stream ends with a `cancelled` event. `cancelled: false` when the turn already ended.
    Another user's (or an unknown) turn id is 404."""
    if TURNS.cancel(turn_id, current.user.id):
        return CancelOut(cancelled=True)
    if TURNS.known(turn_id, current.user.id):
        return CancelOut(cancelled=False)
    raise _err(404, "turn_not_found", "no such turn")


# --- providers --------------------------------------------------------------------------


class ProviderModelOut(BaseModel):
    id: str
    name: str
    input_usd_per_mtok: str
    output_usd_per_mtok: str
    default: bool


class ProviderOut(BaseModel):
    id: ai_providers.ProviderId
    name: str
    configured: bool
    reason: str | None
    tools: bool
    vision: bool
    models: list[ProviderModelOut]


class ModelRefOut(BaseModel):
    provider: ai_providers.ProviderId
    model: str | None


class TranscriptionOut(BaseModel):
    configured: bool
    reason: str | None
    languages: list[str]


class ProvidersOut(BaseModel):
    default: ModelRefOut
    fast: ModelRefOut
    providers: list[ProviderOut]
    transcription: TranscriptionOut


@router.get("/providers", response_model=ProvidersOut)
async def list_providers(
    request: Request, _current: Current, settings: SettingsDep
) -> ProvidersOut:
    """Claude, Gemini and OpenAI with the models each offers now: listed by the provider (its
    models endpoint, cached) and priced. A provider without a key is not configured, with a
    fixed reason; nothing is simulated."""
    body = await ai_providers.catalog(settings, _claude(request), _others(request))
    return ProvidersOut.model_validate(body)


# --- conversations ----------------------------------------------------------------------


class ForkRefOut(BaseModel):
    conversation_id: uuid.UUID | None
    message_id: int | None


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str
    agent: str | None
    created_at: datetime
    updated_at: datetime
    provider: ai_providers.ProviderId
    model: str
    archived_at: datetime | None
    forked_from: ForkRefOut | None
    message_count: int


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    created_at: datetime
    cost_usd: Decimal | None
    model: str | None
    provider: str | None
    status: str


class ConversationDetail(ConversationOut):
    messages: list[MessageOut]


def _conv_out(c: Conversation, message_count: int) -> ConversationOut:
    forked = None
    if c.forked_from_conversation_id is not None or c.forked_from_message_id is not None:
        forked = ForkRefOut(
            conversation_id=c.forked_from_conversation_id, message_id=c.forked_from_message_id
        )
    return ConversationOut(
        id=c.id, title=c.title, agent=c.agent, created_at=c.created_at, updated_at=c.updated_at,
        provider=ai_providers.effective_provider(c.provider), model=c.model,
        archived_at=c.archived_at, forked_from=forked, message_count=message_count,
    )  # fmt: skip


_VISIBLE = Message.role.in_(("user", "assistant")) & (func.length(func.btrim(Message.content)) > 0)


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def _counts(db: Any, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = await db.execute(
        select(Message.conversation_id, func.count())
        .where(Message.conversation_id.in_(ids), _VISIBLE)
        .group_by(Message.conversation_id)
    )
    return {cid: int(n) for cid, n in rows.all()}


async def _owned(db: Any, user_id: uuid.UUID, conversation_id: uuid.UUID) -> Conversation:
    try:
        return await chat.get_conversation(db, user_id, conversation_id)
    except chat.ConversationNotFound as exc:
        raise HTTPException(404, {"code": exc.code, "message": str(exc)}) from None


@router.get("/conversations", response_model=Page[ConversationOut])
async def list_conversations(
    db: DbSession,
    current: Current,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str | None = Query(None, min_length=1, max_length=200),
    archived: Literal["false", "true", "all"] = "false",
) -> Page[ConversationOut]:
    """Newest first. `q` searches titles and message text (case-insensitive); archived
    conversations are left out unless `archived=true|all`."""
    where = [Conversation.user_id == current.user.id]
    if archived == "false":
        where.append(Conversation.archived_at.is_(None))
    elif archived == "true":
        where.append(Conversation.archived_at.is_not(None))
    if q is not None and q.strip():
        pattern = _like(q.strip())
        in_text = (
            select(Message.id)
            .where(
                Message.conversation_id == Conversation.id,
                Message.role.in_(("user", "assistant")),
                Message.content.ilike(pattern, escape="\\"),
            )
            .exists()
        )
        where.append(Conversation.title.ilike(pattern, escape="\\") | in_text)
    total = await db.scalar(select(func.count()).select_from(Conversation).where(*where))
    rows = (
        await db.scalars(
            select(Conversation)
            .where(*where)
            .order_by(Conversation.updated_at.desc(), Conversation.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    counts = await _counts(db, [c.id for c in rows])
    return Page(
        items=[_conv_out(c, counts.get(c.id, 0)) for c in rows],
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )


def _message_out(m: Message) -> MessageOut:
    return MessageOut(
        id=m.id, role=m.role, content=m.content, created_at=m.created_at, cost_usd=m.cost_usd,
        model=m.model, provider=m.provider, status=m.status,
    )  # fmt: skip


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
async def get_conversation(
    conversation_id: uuid.UUID, db: DbSession, current: Current
) -> ConversationDetail:
    conv = await _owned(db, current.user.id, conversation_id)
    rows: list[Message] = await chat.messages_of(db, conv.id)
    shown = [_message_out(m) for m in rows if chat.visible(m)]
    return ConversationDetail(**_conv_out(conv, len(shown)).model_dump(), messages=shown)


class ConversationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    archived: bool | None = None
    # Must be offered by GET /providers for the conversation's provider.
    model: str | None = Field(default=None, min_length=1, max_length=128)


@router.patch(
    "/conversations/{conversation_id}",
    response_model=ConversationOut,
    responses={404: {}, 422: {}},
)
async def patch_conversation(
    conversation_id: uuid.UUID,
    body: ConversationPatch,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
) -> ConversationOut:
    conv = await _owned(db, current.user.id, conversation_id)
    if body.model is not None:
        provider = ai_providers.effective_provider(conv.provider)
        ok = await ai_providers.model_available(
            provider, body.model, settings, _claude(request), _others(request)
        )
        if not ok:
            raise _err(422, "model_not_available", "that model is not offered for this provider")
        conv.model = body.model
    if body.title is not None:
        title = " ".join(body.title.split())
        if not title:
            raise _err(422, "invalid_title", "the title cannot be blank")
        conv.title = title
    if body.archived is not None:
        conv.archived_at = (conv.archived_at or datetime.now(UTC)) if body.archived else None
    await db.commit()
    await db.refresh(conv)
    counts = await _counts(db, [conv.id])
    return _conv_out(conv, counts.get(conv.id, 0))


@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {}},
)
async def delete_conversation(
    conversation_id: uuid.UUID, request: Request, db: DbSession, current: CsrfProtected
) -> None:
    """Deletes the conversation and its messages and tool calls. Usage rows, approvals and
    artifacts keep their own records with the link cleared; uploaded files expire as usual."""
    conv = await _owned(db, current.user.id, conversation_id)
    await db.delete(conv)
    audit.record(
        db,
        "ai_conversation_deleted",
        audit.ClientInfo.from_request(request),
        actor_user_id=current.user.id,
        details={"conversation_id": str(conversation_id)},
    )
    await db.commit()


class ForkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: int = Field(ge=1)
    include: Literal["before", "through"]


@router.post(
    "/conversations/{conversation_id}/fork",
    response_model=ConversationOut,
    status_code=status.HTTP_201_CREATED,
    responses={404: {}, 409: {}, 422: {}},
)
async def fork_conversation(
    conversation_id: uuid.UUID,
    body: ForkIn,
    request: Request,
    current: CsrfProtected,
    settings: SettingsDep,
) -> ConversationOut:
    """A new conversation holding a copy of the history up to (`before`: excluding,
    `through`: including) one visible message. Edit = fork before a user message, then send
    the edited text; regenerate = fork before the user message that produced the answer, then
    resend it; branch = fork through any message. The source is never changed."""
    try:
        conv, copied = await chat.fork(
            request.app.state.sessionmaker,
            user_id=current.user.id,
            conversation_id=conversation_id,
            message_id=body.message_id,
            include=body.include,
            max_messages=settings.AI_CONVERSATION_MAX_MESSAGES,
        )
    except chat.ConversationError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from None
    return _conv_out(conv, copied)


# --- fast text intelligence --------------------------------------------------------------

Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class CorrectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=8000)
    mode: assist.Mode = "correct"
    target_language: assist.Lang | None = None
    language_hint: Literal["en", "te", "hi", "mixed"] | None = None
    vocabulary: list[Term] = Field(default_factory=list, max_length=100)


class CorrectOut(BaseModel):
    text: str
    mode: assist.Mode
    notes: list[str]
    model: str
    cost_usd: str


class ProjectRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ExtractIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=20_000)
    source: Literal[
        "voice", "message", "conversation", "audio", "document", "selection", "artifact"
    ] = "message"
    today: date | None = None  # the user's date; default: today in Asia/Kolkata
    timezone: str = Field(default="Asia/Kolkata", min_length=1, max_length=64)
    projects: list[ProjectRef] = Field(default_factory=list, max_length=100)
    vocabulary: list[Term] = Field(default_factory=list, max_length=100)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown timezone") from None
        return v


class ReminderOut(BaseModel):
    date: str
    time: str | None


class ExtractedTask(BaseModel):
    title: str
    description: str
    project_id: str | None
    checklist: list[str]
    date: str | None
    time: str | None
    tags: list[str]
    reminder: ReminderOut | None
    depends_on: list[int]
    source_quote: str


class ExtractedNote(BaseModel):
    title: str
    markdown: str


class ExtractOut(BaseModel):
    tasks: list[ExtractedTask]
    notes: list[ExtractedNote]
    questions: list[str]
    model: str
    cost_usd: str


async def _fast(request: Request, user_id: uuid.UUID, settings: Any) -> tuple[ClaudeGateway, str]:
    gateway = _gateway(request)
    model: str = settings.fast_model
    if not model:
        raise _err(503, "fast_model_not_configured", "AI_MODEL_FAST and AI_MODEL_ROUTER are empty")
    await _rate_limit(request, user_id, settings.AI_ASSIST_REQUESTS_PER_MINUTE, "ai-assist")
    return gateway, model


def _gateway_http(exc: GatewayError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "message": str(exc)})


@router.post(
    "/correct",
    response_model=CorrectOut,
    responses={402: {}, 422: {}, 429: {}, 502: {}, 503: {}, 504: {}},
)
async def correct_text(
    body: CorrectIn, request: Request, current: CsrfProtected, settings: SettingsDep
) -> CorrectOut:
    """Correct, refine, structure, summarize, rewrite or translate a text on the fast model.
    Names, dates, numbers, technical terms and `vocabulary` are kept; anything that went
    missing is listed in `notes`. Personal data is redacted before the call and restored after.
    Nothing is stored."""
    if body.mode == "translate" and body.target_language is None:
        raise _err(422, "target_language_required", "translate needs target_language")
    gateway, model = await _fast(request, current.user.id, settings)
    try:
        res = await assist.correct(
            gateway, model, text=body.text, mode=body.mode,
            target_language=body.target_language, language_hint=body.language_hint,
            vocabulary=body.vocabulary,
        )  # fmt: skip
    except GatewayError as exc:
        raise _gateway_http(exc) from None
    log.info("ai_correct", mode=body.mode, chars=len(body.text))  # never the text
    return CorrectOut(**res.data, model=res.model, cost_usd=str(res.cost_usd))


@router.post(
    "/extract",
    response_model=ExtractOut,
    responses={402: {}, 422: {}, 429: {}, 502: {}, 503: {}, 504: {}},
)
async def extract_items(
    body: ExtractIn, request: Request, current: CsrfProtected, settings: SettingsDep
) -> ExtractOut:
    """Tasks, notes and open questions found in a text, for the browser to review. Dates,
    times and reminders only when the text states them (else null plus a question). Nothing
    is written: the app saves what the user keeps through its own services."""
    gateway, model = await _fast(request, current.user.id, settings)
    try:
        res = await assist.extract(
            gateway, model, text=body.text, source=body.source,
            today=body.today or datetime.now(IST).date(), timezone=body.timezone,
            projects=[(p.id, p.name) for p in body.projects], vocabulary=body.vocabulary,
        )  # fmt: skip
    except GatewayError as exc:
        raise _gateway_http(exc) from None
    log.info("ai_extract", source=body.source, tasks=len(res.data["tasks"]))
    return ExtractOut(**res.data, model=res.model, cost_usd=str(res.cost_usd))


# --- approvals --------------------------------------------------------------------------


class ApprovalOut(BaseModel):
    id: uuid.UUID
    agent: str
    action: str
    summary: str
    payload: dict[str, Any]
    status: str
    conversation_id: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    result: dict[str, Any] | None
    error: str | None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "reject"]
    password: str | None = Field(default=None, max_length=1024)


def _approval_out(a: Approval) -> ApprovalOut:
    return ApprovalOut(
        id=a.id,
        agent=a.agent,
        action=a.action,
        summary=a.summary,
        payload=a.payload,
        status=a.status,
        conversation_id=a.conversation_id,
        created_at=a.created_at,
        expires_at=a.expires_at,
        decided_at=a.decided_at,
        result=a.result,
        error=a.error,
    )


@router.get("/approvals", response_model=list[ApprovalOut])
async def list_approvals(
    db: DbSession,
    _: AdminRequired,
    status: Literal["pending", "approved", "rejected", "executed", "failed", "expired"]
    | None = "pending",
    limit: int = Query(50, ge=1, le=200),
) -> list[ApprovalOut]:
    await approvals.expire(db)
    await db.commit()
    q = select(Approval).order_by(Approval.created_at.desc()).limit(limit)
    if status is not None:
        q = q.where(Approval.status == status)
    return [_approval_out(a) for a in (await db.scalars(q)).all()]


@router.post("/approvals/{approval_id}", response_model=ApprovalOut)
async def decide_approval(
    approval_id: uuid.UUID,
    body: DecisionIn,
    request: Request,
    db: DbSession,
    admin: AdminRequired,
    settings: SettingsDep,
) -> ApprovalOut:
    if body.action == "approve":
        ok = bool(body.password) and await asyncio.to_thread(
            verify_password, admin.user.password_hash, body.password or ""
        )
        if not ok:
            raise HTTPException(
                403, {"code": "reauth_failed", "message": "password re-authentication failed"}
            )
    state = request.app.state
    deps = approvals.ExecDeps(
        settings=settings,
        redis=getattr(state, "redis", None),
        adapters=dict(getattr(state, "trading_adapters", {})),
    )
    try:
        row = await approvals.decide(
            state.sessionmaker, deps, approval_id, admin.user.id, body.action
        )
    except approvals.ApprovalError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from None
    audit.record(
        db,
        "ai_approval_decided",
        audit.ClientInfo.from_request(request),
        actor_user_id=admin.user.id,
        details={"approval_id": str(row.id), "action": row.action, "status": row.status},
    )
    await db.commit()
    return _approval_out(row)


# --- usage ------------------------------------------------------------------------------


class BudgetOut(BaseModel):
    budget: str
    spent_usd: Decimal
    limit_usd: Decimal
    remaining_usd: Decimal


class UsageOut(BaseModel):
    month_start: datetime
    resets_at: datetime
    spent_usd: Decimal
    limit_usd: Decimal
    remaining_usd: Decimal
    calls: int
    budgets: list[BudgetOut]
    configured: bool


@router.get("/usage", response_model=UsageOut)
async def usage(
    request: Request, db: DbSession, _: AdminRequired, settings: SettingsDep
) -> UsageOut:
    start = month_start()
    rows = (
        await db.execute(
            select(Usage.budget, func.coalesce(func.sum(Usage.cost_usd), 0), func.count())
            .where(Usage.at >= start)
            .group_by(Usage.budget)
        )
    ).all()
    spent = {b: Decimal(v) for b, v, _n in rows}
    calls = sum(int(n) for _b, _v, n in rows)
    # Spend that counts toward the monthly cap: a metered budget (docs/39) is listed below with
    # what it spent but is left out of this total. With no metered budget this is every budget.
    total = sum((v for b, v in spent.items() if b not in settings.ai_metered_budgets), Decimal(0))
    cap = settings.AI_MONTHLY_BUDGET_USD
    budgets = [
        BudgetOut(
            budget=b,
            spent_usd=spent.get(b, Decimal(0)),
            limit_usd=lim,
            remaining_usd=max(lim - spent.get(b, Decimal(0)), Decimal(0)),
        )
        for b, lim in settings.AI_AGENT_BUDGETS_USD.items()
    ]
    gw = getattr(request.app.state, "ai", None)
    return UsageOut(
        month_start=start,
        resets_at=next_month_start(),
        spent_usd=total,
        limit_usd=cap,
        remaining_usd=max(cap - total, Decimal(0)),
        calls=calls,
        budgets=budgets,
        configured=bool(gw is not None and gw.configured),
    )


__all__ = ["router"]
