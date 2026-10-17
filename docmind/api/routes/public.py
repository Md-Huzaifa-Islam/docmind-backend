"""Public endpoints used by the embeddable widget. Anonymous, keyed by the knowledge base's
public key, rate limited per IP, and CORS-enabled for the configured sites."""

import re
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from docmind.answering.conversation import run_turn, title_from
from docmind.api.deps import Db, parse_id
from docmind.api.routes.auth import client_ip
from docmind.api.routes.chat import SSE_HEADERS, FeedbackIn, chunk_view, save_feedback, starter_questions
from docmind.core import ratelimit
from docmind.core.config import get_settings
from docmind.core.errors import AppError, not_found
from docmind.core.kb_settings import CamelModel, load_settings
from docmind.db.models import Chunk, Conversation, Document, KnowledgeBase, Message

router = APIRouter(prefix="/public", tags=["public widget"])

_ANON = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class PublicChatIn(CamelModel):
    anon_id: str = Field(min_length=8, max_length=64)
    conversation_id: uuid.UUID | None = None
    message: str = Field(min_length=1, max_length=1000)


class PublicFeedbackIn(FeedbackIn):
    anon_id: str = Field(min_length=8, max_length=64)


def _kb(db: Session, public_key: str, request: Request) -> KnowledgeBase:
    kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.public_key == public_key))
    if kb is None:
        raise AppError(404, "NOT_FOUND", "Unknown widget key")
    allowed = load_settings(kb.settings).allowed_origins
    origin = request.headers.get("origin")
    if allowed and origin and origin not in allowed:
        raise AppError(403, "ORIGIN_NOT_ALLOWED", "This site is not allowed to use this widget")
    return kb


@router.get("/{public_key}/config")
def widget_config(public_key: str, request: Request, db: Db) -> dict[str, Any]:
    kb = _kb(db, public_key, request)
    s = load_settings(kb.settings)
    return {
        "kbName": kb.name,
        "title": s.widget_theme.title,
        "color": s.widget_theme.color,
        "welcomeMessage": s.widget_theme.welcome_message,
        "supportUrl": s.support_url,
        "starters": starter_questions(db, kb.id, 3),
    }


@router.post("/{public_key}/chat", response_class=StreamingResponse)
def widget_chat(public_key: str, body: PublicChatIn, request: Request, db: Db) -> StreamingResponse:
    """SSE like the app chat, without the retrieval debug event. 20 requests/min per IP."""
    kb = _kb(db, public_key, request)
    ratelimit.enforce(f"widget:{kb.id}:{client_ip(request)}", get_settings().public_rate_limit_per_minute)
    if not _ANON.match(body.anon_id):
        raise AppError(422, "VALIDATION_FAILED", "anonId must be 8-64 letters, digits, - or _")
    question = body.message.strip()
    if body.conversation_id:
        conv = db.get(Conversation, body.conversation_id)
        if conv is None or conv.kb_id != kb.id or conv.anon_id != body.anon_id:
            raise not_found("Conversation")
    else:
        conv = Conversation(kb_id=kb.id, anon_id=body.anon_id, channel="widget", title=title_from(question))
        db.add(conv)
        db.commit()
    return StreamingResponse(
        run_turn(conv.id, kb.id, question, include_debug=False),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get("/{public_key}/chunks/{chunk_id}")
def widget_chunk(public_key: str, chunk_id: str, request: Request, db: Db) -> dict[str, Any]:
    kb = _kb(db, public_key, request)
    row = db.execute(
        select(Chunk, Document)
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.id == parse_id(chunk_id, "Chunk"), Chunk.kb_id == kb.id)
    ).first()
    if row is None:
        raise AppError(404, "NOT_FOUND", "This source is no longer available")
    view = chunk_view(db, row[0], row[1])
    view["fileUrl"] = None  # files stay private; the widget shows the passage
    return view


@router.post("/{public_key}/messages/{message_id}/feedback")
def widget_feedback(
    public_key: str, message_id: str, body: PublicFeedbackIn, request: Request, db: Db
) -> dict[str, Any]:
    kb = _kb(db, public_key, request)
    ratelimit.enforce(f"widget-fb:{kb.id}:{client_ip(request)}", 60)
    row = db.execute(
        select(Message, Conversation)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Message.id == parse_id(message_id, "Message"),
            Conversation.kb_id == kb.id,
            Conversation.anon_id == body.anon_id,
        )
    ).first()
    if row is None:
        raise not_found("Message")
    return save_feedback(db, row[0], body)
