"""Runs one chat turn against a conversation and persists both messages. Shared by the
in-app chat and the public widget; yields SSE-ready events."""

import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any

from sqlalchemy import select

from docmind.answering.service import AnswerResult, answer_question
from docmind.core.kb_settings import load_settings
from docmind.db.models import Conversation, KnowledgeBase, Message, utcnow
from docmind.db.session import session_scope

log = logging.getLogger("docmind.chat")
HISTORY_MESSAGES = 6


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def message_json(m: Message) -> dict[str, Any]:
    return {
        "id": str(m.id),
        "conversationId": str(m.conversation_id),
        "role": m.role,
        "content": m.content,
        "citations": m.citations or [],
        "confidence": m.confidence,
        "confidenceLabel": m.confidence_label,
        "refused": m.refused,
        "latencyMs": m.latency_ms,
        "createdAt": m.created_at.isoformat(),
    }


def title_from(question: str) -> str:
    t = " ".join(question.split())
    return t if len(t) <= 60 else t[:57].rstrip() + "…"


def run_turn(
    conversation_id: uuid.UUID, kb_id: uuid.UUID, question: str, include_debug: bool = True
) -> Iterator[str]:
    """Streams `meta`, `retrieval` (when include_debug), `delta`, and `done` (or `error`)."""
    try:
        with session_scope() as db:
            kb = db.get(KnowledgeBase, kb_id)
            if kb is None:
                yield sse("error", {"code": "NOT_FOUND", "message": "Knowledge base not found"})
                return
            settings = load_settings(kb.settings)
            prior = db.scalars(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at.desc())
                .limit(HISTORY_MESSAGES)
            ).all()
            history = [(m.role, m.content) for m in reversed(prior)]
            user_msg = Message(conversation_id=conversation_id, role="user", content=question)
            db.add(user_msg)
            db.flush()
            yield sse("meta", {"conversationId": str(conversation_id), "userMessageId": str(user_msg.id)})
            db.commit()

            gen = answer_question(db, kb_id, settings, question, history)
            result: AnswerResult | None = None
            while True:
                try:
                    event = next(gen)
                except StopIteration as stop:
                    result = stop.value
                    break
                if event["type"] == "retrieval":
                    if include_debug:
                        yield sse("retrieval", event)
                else:
                    yield sse("delta", {"text": event["text"]})
            assert result is not None
            msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=result.answer,
                citations=[c.as_json() for c in result.citations],
                confidence=result.confidence,
                confidence_label=result.confidence_label,
                refused=result.refused,
                retrieval_debug={**result.debug, "firstTokenMs": result.first_token_ms},
                latency_ms=result.latency_ms,
                tokens_in=result.usage.tokens_in,
                tokens_out=result.usage.tokens_out,
            )
            db.add(msg)
            conv = db.get(Conversation, conversation_id)
            if conv is not None:
                conv.updated_at = utcnow()
            db.flush()
            out = message_json(msg)
            if include_debug:
                out["retrievalDebug"] = msg.retrieval_debug
            db.commit()
            yield sse(
                "done", {"message": out, "supportUrl": settings.support_url if result.refused else None}
            )
    except Exception:
        log.exception("chat turn failed")
        yield sse("error", {"code": "INTERNAL", "message": "Something went wrong while answering"})
