"""Conversations with the agents: storage, history replay and one turn.

Storage (ai.conversations / ai.messages): every API message of a turn is a row, with
`blocks` holding the exact content as sent (user side, redacted) or received (Claude's,
thinking blocks unchanged). The next turn replays them byte-for-byte, which keeps both the
prompt cache and Claude's thinking blocks valid. `content` holds the readable text: the
user's own words, Claude's answer; tool-only rows have empty content and are hidden from the
conversation view. A conversation longer than AI_CONVERSATION_MAX_MESSAGES must be continued
in a new one (older turns are never edited or dropped).

Gemini and OpenAI conversations (text only, docs/26) replay as plain text turns: the user's
stamped words and workspace summary, and the visible answers. A stopped turn (cancel) saves
the user's message and the partial answer with status `cancelled`; consecutive user turns
(after a stop with no answer, or a fork through a user message) are merged on replay.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import loop
from app.ai.agents import BUDGET_OF, ROUTER_SYSTEM, SYSTEM, TEXT_SYSTEM, AgentName, parse_route
from app.ai.budget import IST
from app.ai.gateway import ClaudeGateway
from app.ai.providers.base import HttpTextProvider
from app.ai.redact import Redactor
from app.ai.tools.registry import Registry, ToolContext
from app.models.ai import Conversation, Message
from app.plugins.context import AiCategory, AiNecessity, AiPurpose, ai_purpose
from app.services import chat_attachments as files


class ConversationError(Exception):
    code = "conversation_error"
    status = 409


class ConversationNotFound(ConversationError):
    code = "not_found"
    status = 404


class ForkPointNotFound(ConversationError):
    code = "message_not_found"
    status = 404


def _text(blocks: Sequence[dict[str, Any]]) -> str:
    return "".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text").strip()


def visible(m: Message) -> bool:
    """Rows the conversation view shows: the user's words and Claude's answers."""
    return m.role in ("user", "assistant") and bool(m.content.strip())


def _merge(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Consecutive turns of the same role become one (the API wants them alternating). Only
    happens after a stop with no answer or a fork through a user message; a normal history
    is returned unchanged, so the prompt cache still matches."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            prev = out[-1]
            a, b = prev["content"], m["content"]
            if isinstance(a, str) and isinstance(b, str):
                prev["content"] = f"{a}\n\n{b}"
            else:
                la = a if isinstance(a, list) else [{"type": "text", "text": a}]
                lb = b if isinstance(b, list) else [{"type": "text", "text": b}]
                prev["content"] = [*la, *lb]
            continue
        out.append(dict(m))
    return out


def replay(rows: Sequence[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in rows:
        if m.role not in ("user", "assistant"):
            continue
        if m.blocks is not None:
            if not m.blocks:  # a stopped turn with no answer
                continue
            out.append({"role": m.role, "content": m.blocks})
        elif m.content.strip():  # a turn from before the Claude gateway: plain text
            out.append({"role": m.role, "content": m.content})
    return _merge(out)


def text_history(rows: Sequence[Message]) -> list[dict[str, Any]]:
    """Plain text turns for Gemini / OpenAI: the user's stamped words (and workspace text),
    the visible answers. Tool rows and empty stops are left out."""
    out: list[dict[str, Any]] = []
    for m in rows:
        if not visible(m):
            continue
        text = m.content
        if m.role == "user" and m.blocks:
            text = (
                "\n\n".join(str(b.get("text", "")) for b in m.blocks if b.get("type") == "text")
                or m.content
            )
        out.append({"role": m.role, "content": text})
    return _merge(out)


async def get_conversation(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID
) -> Conversation:
    conv = await db.scalar(
        select(Conversation).where(
            Conversation.id == conversation_id, Conversation.user_id == user_id
        )
    )
    if conv is None:
        raise ConversationNotFound("conversation not found")
    return conv


async def messages_of(db: AsyncSession, conversation_id: uuid.UUID) -> list[Message]:
    return list(
        (
            await db.scalars(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.id)
            )
        ).all()
    )


COPIED = (
    "role", "content", "model", "status", "error", "prompt_tokens", "completion_tokens",
    "duration_ms", "provider", "fallback_reason", "cost_usd",
)  # fmt: skip


async def fork(
    maker: async_sessionmaker[AsyncSession],
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    message_id: int,
    include: str,
    max_messages: int,
) -> tuple[Conversation, int]:
    """A new conversation (same owner, provider, model and agent) with a copy of the rows up
    to a visible message: `before` excludes it, `through` includes it. Trailing tool steps are
    left out so the copy ends on a readable message (a valid history to continue). Rows keep
    their exact blocks, so a Claude history still replays byte-for-byte. Returns the new
    conversation and its count of visible messages."""
    async with maker() as db, db.begin():
        src = await get_conversation(db, user_id, conversation_id)
        rows = await messages_of(db, src.id)
        at = next((i for i, m in enumerate(rows) if m.id == message_id), None)
        if at is None or not visible(rows[at]):
            raise ForkPointNotFound("message not found in this conversation")
        keep = rows[: at + 1] if include == "through" else rows[:at]
        while keep and not visible(keep[-1]):
            keep.pop()
        if len(keep) > max_messages:
            raise ConversationError("this history is too long to copy")
        new = Conversation(
            user_id=user_id,
            title=src.title,
            model=src.model,
            provider=src.provider,
            context=src.context,
            agent=src.agent,
            forked_from_conversation_id=src.id,
            forked_from_message_id=message_id,
        )
        db.add(new)
        await db.flush()
        for m in keep:
            db.add(
                Message(
                    conversation_id=new.id,
                    blocks=list(m.blocks) if m.blocks is not None else None,
                    **{k: getattr(m, k) for k in COPIED},
                )
            )
        await db.flush()
        await db.refresh(new)
    return new, sum(1 for m in keep if visible(m))


async def route(gateway: ClaudeGateway, text: str, user_id: uuid.UUID | None) -> AgentName:
    """The router model picks the agent (AI_MODEL_ROUTER); general when it is off."""
    model = gateway.settings.AI_MODEL_ROUTER.strip()
    if not model:
        return "general"
    # The router picks the agent for the user's message: part of answering it.
    with ai_purpose(AiPurpose.human_reasoning, AiNecessity.user_requested, AiCategory.chat):
        res = await gateway.call(
            agent="router",
            budget=BUDGET_OF["router"],
            system=ROUTER_SYSTEM,
            messages=[{"role": "user", "content": text[:2000]}],
            model=model,
            max_tokens=1024,
        )
    return parse_route(res.text)


@dataclass(slots=True)
class TurnResult:
    conversation_id: uuid.UUID
    agent: str
    text: str
    cost_usd: Decimal
    steps: int
    stop_reason: str
    approvals: list[uuid.UUID]
    message_id: int | None
    provider: str = "anthropic"
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


def _stamp(prompt: str) -> str:
    """The date goes with the user's message, not the system prompt (which stays cached)."""
    now = datetime.now(UTC).astimezone(IST)
    return f"[{now:%a %d %b %Y, %H:%M} IST]\n{prompt}"


async def start(
    maker: async_sessionmaker[AsyncSession],
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID | None,
    agent: AgentName,
    title: str,
    model: str,
    provider: str = "anthropic",
) -> tuple[Conversation, list[dict[str, Any]]]:
    """The conversation (created when new) and its history to replay. A model chosen for an
    existing conversation becomes its model."""
    async with maker() as db, db.begin():
        if conversation_id is None:
            conv = Conversation(
                user_id=user_id,
                title=title[:200] or "New chat",
                model=model,
                provider=provider,
                agent=agent,
            )
            db.add(conv)
            await db.flush()
            return conv, []
        conv = await get_conversation(db, user_id, conversation_id)
        if model and conv.model != model:
            conv.model = model
        rows = await messages_of(db, conv.id)
    history = replay(rows) if provider == "anthropic" else text_history(rows)
    return conv, history


def user_blocks(
    prompt: str,
    context: str | None,
    attachments: Sequence[dict[str, Any]],
    redactor: Redactor,
) -> list[dict[str, Any]]:
    """The user's message as stored and sent: the stamped words, the workspace text, the
    attachment references; redacted."""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": _stamp(prompt)}]
    if context:
        blocks.append({"type": "text", "text": context})
    # Files go as references (app/services/chat_attachments.py): stored as such, expanded
    # from disk for Claude on this turn and every replay.
    blocks.extend(attachments)
    content: list[dict[str, Any]] = redactor.messages([{"role": "user", "content": blocks}])[0][
        "content"
    ]
    return content


async def _touch(db: AsyncSession, conversation_id: uuid.UUID, agent: str) -> None:
    await db.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(updated_at=func.now(), agent=agent)
    )


def _check_room(settings: Any, history: Sequence[Any]) -> None:
    if len(history) + 2 > settings.AI_CONVERSATION_MAX_MESSAGES:
        raise ConversationError("this conversation is full; continue in a new chat")


async def turn(
    gateway: ClaudeGateway,
    registry: Registry,
    ctx: ToolContext,
    *,
    conversation: Conversation,
    history: list[dict[str, Any]],
    prompt: str,
    agent: AgentName,
    on_event: loop.OnEvent | None = None,
    context: str | None = None,
    attachments: Sequence[dict[str, Any]] = (),
    model: str | None = None,
    tools_enabled: bool = True,
) -> TurnResult:
    """One turn. `context` is extra read-only data the app sent with the message (the user's
    workspace, app/ai/workspace.py): a second text block, redacted like the rest, kept in the
    stored blocks so the turn replays exactly; the readable message stays the user's words."""
    settings = ctx.settings
    _check_room(settings, history)
    model = model or settings.AI_MODEL_MAIN
    sent_user = {
        "role": "user",
        "content": user_blocks(prompt, context, attachments, ctx.redactor),
    }
    to_claude = _merge([*history, sent_user])
    has_files = any(
        isinstance(b, dict) and b.get("type") == files.REF_TYPE
        for m in to_claude
        if isinstance(m.get("content"), list)
        for b in m["content"]
    )
    if has_files and ctx.user_id is not None:
        to_claude = await asyncio.to_thread(files.expand, settings, ctx.user_id, to_claude)
    # Why these calls happen (ai.usage attribution): a user's chat turn, or the scheduled
    # daily / weekly report (app/ai/reports.py, agent "report"), which nobody typed.
    purpose = (
        ai_purpose(AiPurpose.other, AiNecessity.required, AiCategory.other)
        if agent == "report"
        else ai_purpose(AiPurpose.human_reasoning, AiNecessity.user_requested, AiCategory.chat)
    )
    with purpose:
        result = await loop.run(
            gateway,
            registry,
            ctx,
            # Without tools (Compare mode) the agent prompts would promise lookups it cannot do.
            system=SYSTEM[agent] if tools_enabled else TEXT_SYSTEM,
            budget=BUDGET_OF[agent],
            history=to_claude,
            model=model,
            on_event=on_event,  # text and tool events stream to the client as they happen
            tools_enabled=tools_enabled,
        )
    last_id: int | None = None
    async with ctx.maker() as db, db.begin():
        db.add(
            Message(
                conversation_id=conversation.id,
                role="user",
                content=prompt,
                blocks=sent_user["content"],
                status="complete",
            )
        )
        for i, m in enumerate(result.messages):
            final = i == len(result.messages) - 1
            row = Message(
                conversation_id=conversation.id,
                role=m["role"],
                # Only the turn's answer is readable text; tool steps stay as blocks.
                content=result.text if final and m["role"] == "assistant" else "",
                blocks=m["content"],
                model=model if m["role"] == "assistant" else None,
                provider="anthropic" if m["role"] == "assistant" else None,
                status="complete",
                cost_usd=result.cost_usd if final else None,
                prompt_tokens=result.input_tokens if final else None,
                completion_tokens=result.output_tokens if final else None,
            )
            db.add(row)
            await db.flush()
            last_id = int(row.id)
        await _touch(db, conversation.id, agent)
    return TurnResult(
        conversation.id,
        agent,
        result.text,
        result.cost_usd,
        result.steps,
        result.stop_reason,
        result.approvals,
        last_id,
        "anthropic",
        model,
        result.input_tokens,
        result.output_tokens,
    )


async def text_turn(
    provider: HttpTextProvider,
    maker: async_sessionmaker[AsyncSession],
    settings: Any,
    *,
    conversation: Conversation,
    history: list[dict[str, Any]],
    prompt: str,
    model: str,
    on_event: loop.OnEvent | None = None,
    context: str | None = None,
) -> TurnResult:
    """One Gemini / OpenAI turn: plain text, no tools, charged to the chat budget."""
    _check_room(settings, history)
    redactor = Redactor()
    blocks = user_blocks(prompt, context, (), redactor)
    text_in = "\n\n".join(str(b.get("text", "")) for b in blocks)

    async def on_text(piece: str) -> None:
        if on_event is not None:
            await on_event("text", {"delta": piece})

    with ai_purpose(AiPurpose.human_reasoning, AiNecessity.user_requested, AiCategory.chat):
        res = await provider.stream(
            agent="general",
            budget=BUDGET_OF["general"],
            system=TEXT_SYSTEM,
            messages=_merge([*history, {"role": "user", "content": text_in}]),
            model=model,
            on_text=on_text,
            conversation_id=conversation.id,
            redactor=redactor,
        )
    async with maker() as db, db.begin():
        db.add(
            Message(
                conversation_id=conversation.id,
                role="user",
                content=prompt,
                blocks=blocks,
                status="complete",
            )
        )
        row = Message(
            conversation_id=conversation.id,
            role="assistant",
            content=res.text,
            blocks=[{"type": "text", "text": res.text}] if res.text else [],
            model=model,
            provider=provider.id,
            status="complete",
            cost_usd=res.cost_usd,
            prompt_tokens=res.usage.prompt_tokens,
            completion_tokens=res.usage.output_tokens,
            duration_ms=res.latency_ms,
        )
        db.add(row)
        await db.flush()
        await _touch(db, conversation.id, conversation.agent or "general")
    return TurnResult(
        conversation.id,
        conversation.agent or "general",
        res.text,
        res.cost_usd,
        1,
        res.stop_reason,
        [],
        int(row.id),
        provider.id,
        model,
        res.usage.prompt_tokens,
        res.usage.output_tokens,
    )


async def save_cancelled(
    maker: async_sessionmaker[AsyncSession],
    *,
    conversation: Conversation,
    prompt: str,
    partial: str,
    provider: str,
    model: str,
    agent: str,
    context: str | None = None,
    attachments: Sequence[dict[str, Any]] = (),
    duration_ms: int | None = None,
) -> int:
    """A stopped turn: the user's message and the partial answer (status `cancelled`). The
    partial answer is stored as plain text, so it replays like any answer (an empty one is
    skipped on replay)."""
    blocks = user_blocks(prompt, context, attachments, Redactor())
    text = partial.strip()
    async with maker() as db, db.begin():
        db.add(
            Message(
                conversation_id=conversation.id,
                role="user",
                content=prompt,
                blocks=blocks,
                status="complete",
            )
        )
        row = Message(
            conversation_id=conversation.id,
            role="assistant",
            content=text,
            blocks=[{"type": "text", "text": text}] if text else [],
            model=model,
            provider=provider,
            status="cancelled",
            duration_ms=duration_ms,
        )
        db.add(row)
        await db.flush()
        await _touch(db, conversation.id, agent)
        return int(row.id)


__all__ = [
    "ConversationError",
    "ConversationNotFound",
    "ForkPointNotFound",
    "TurnResult",
    "fork",
    "get_conversation",
    "messages_of",
    "replay",
    "route",
    "save_cancelled",
    "start",
    "text_history",
    "text_turn",
    "turn",
    "user_blocks",
    "visible",
]
