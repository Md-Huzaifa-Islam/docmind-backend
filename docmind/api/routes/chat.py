import uuid
from collections import Counter
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from docmind.answering.conversation import message_json, run_turn, title_from
from docmind.api.deps import CurrentUser, Db, get_kb_for, parse_id
from docmind.core.errors import AppError, not_found
from docmind.core.kb_settings import CamelModel
from docmind.core.redis import get_redis
from docmind.db.models import (
    Chunk,
    Conversation,
    Document,
    DocumentText,
    Feedback,
    KnowledgeBase,
    Message,
    SourceType,
    User,
)
from docmind.llm.embeddings import ProviderError
from docmind.llm.prompts import STARTERS_SYSTEM
from docmind.llm.providers import Usage, get_llm
from docmind.llm.text import lower_first

router = APIRouter(tags=["chat"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


class ChatIn(CamelModel):
    conversation_id: uuid.UUID | None = None
    message: str = Field(min_length=1, max_length=2000)


class ConversationOut(CamelModel):
    id: uuid.UUID
    kb_id: uuid.UUID
    title: str
    channel: str
    created_at: datetime
    updated_at: datetime
    message_count: int = 0


class ConversationUpdate(CamelModel):
    title: str = Field(min_length=1, max_length=200)


class FeedbackIn(CamelModel):
    rating: int = Field(description="1 = thumbs up, -1 = thumbs down")
    comment: str | None = Field(default=None, max_length=2000)


@router.post("/kbs/{kb_id}/chat", response_class=StreamingResponse)
def chat(kb_id: str, body: ChatIn, user: CurrentUser, db: Db) -> StreamingResponse:
    """Server-sent events: `meta`, `retrieval` (debug), `delta` (answer tokens), then `done`
    with the stored message (validated answer, citations, confidence) or `error`."""
    kb = get_kb_for(db, user, kb_id)
    question = body.message.strip()
    if body.conversation_id:
        conv = db.get(Conversation, body.conversation_id)
        if conv is None or conv.kb_id != kb.id or conv.user_id != user.id:
            raise not_found("Conversation")
    else:
        conv = Conversation(kb_id=kb.id, user_id=user.id, channel="app", title=title_from(question))
        db.add(conv)
        db.commit()
    return StreamingResponse(
        run_turn(conv.id, kb.id, question), media_type="text/event-stream", headers=SSE_HEADERS
    )


def _conversation_for(db: Session, user: User, conversation_id: str) -> Conversation:
    conv = db.get(Conversation, parse_id(conversation_id, "Conversation"))
    if conv is None or conv.user_id != user.id:
        raise not_found("Conversation")
    return conv


@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations(user: CurrentUser, db: Db, kb_id: str = Query(alias="kbId")) -> list[ConversationOut]:
    kb = get_kb_for(db, user, kb_id)
    counts = func.count(Message.id).label("n")
    rows = db.execute(
        select(Conversation, counts)
        .outerjoin(Message, Message.conversation_id == Conversation.id)
        .where(Conversation.kb_id == kb.id, Conversation.user_id == user.id)
        .group_by(Conversation.id)
        .order_by(Conversation.updated_at.desc())
        .limit(100)
    ).all()
    return [
        ConversationOut(
            id=c.id,
            kb_id=c.kb_id,
            title=c.title,
            channel=c.channel,
            created_at=c.created_at,
            updated_at=c.updated_at,
            message_count=n,
        )
        for c, n in rows
    ]


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, user: CurrentUser, db: Db) -> dict[str, Any]:
    conv = _conversation_for(db, user, conversation_id)
    messages = db.scalars(
        select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at)
    ).all()
    ratings = dict(
        db.execute(
            select(Feedback.message_id, Feedback.rating).where(
                Feedback.message_id.in_([m.id for m in messages])
            )
        ).all()
    )
    out = []
    for m in messages:
        j = message_json(m)
        j["feedback"] = ratings.get(m.id)
        if m.role == "assistant":
            j["retrievalDebug"] = m.retrieval_debug
        out.append(j)
    return {
        "id": str(conv.id),
        "kbId": str(conv.kb_id),
        "title": conv.title,
        "createdAt": conv.created_at.isoformat(),
        "messages": out,
    }


@router.patch("/conversations/{conversation_id}", response_model=ConversationOut)
def rename_conversation(
    conversation_id: str, body: ConversationUpdate, user: CurrentUser, db: Db
) -> ConversationOut:
    conv = _conversation_for(db, user, conversation_id)
    conv.title = body.title.strip()
    db.commit()
    return ConversationOut(
        id=conv.id,
        kb_id=conv.kb_id,
        title=conv.title,
        channel=conv.channel,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: str, user: CurrentUser, db: Db) -> Response:
    conv = _conversation_for(db, user, conversation_id)
    db.delete(conv)
    db.commit()
    return Response(status_code=204)


def chunk_view(db: Session, chunk: Chunk, document: Document) -> dict[str, Any]:
    """The chunk plus the surrounding passage to show in the source viewer, with highlight
    offsets relative to that passage. PDFs show the whole page; other documents show the
    enclosing section (heading to next heading) capped to ~4,000 characters."""
    row = db.get(DocumentText, document.id)
    full = row.text if row else chunk.text
    blocks = row.blocks if row else []
    start, end = chunk.char_start, chunk.char_end
    if chunk.page_number is not None and blocks:
        page = [b for b in blocks if b.get("page") == chunk.page_number]
        ctx_start = min((b["start"] for b in page), default=start)
        ctx_end = max((b["end"] for b in page), default=end)
    else:
        headings = [b for b in blocks if b.get("kind") == "heading"]
        before = [b["start"] for b in headings if b["start"] <= start]
        after = [b["start"] for b in headings if b["start"] >= end]
        ctx_start = max(before) if before else 0
        ctx_end = min(after) if after else len(full)
    ctx_start = max(ctx_start, start - 2000)
    ctx_end = min(ctx_end, end + 2000)
    context = full[ctx_start:ctx_end]
    return {
        "id": str(chunk.id),
        "documentId": str(document.id),
        "documentTitle": document.title,
        "sourceType": document.source_type.value,
        "uri": document.uri,
        "mime": document.mime,
        "fileUrl": f"/api/v1/documents/{document.id}/file"
        if document.source_type == SourceType.FILE
        else None,
        # Drive documents: `uri` is the file's Google Drive link.
        "pageNumber": chunk.page_number,
        "pageCount": document.page_count,
        "headingPath": chunk.heading_path,
        "text": chunk.text,
        "charStart": start,
        "charEnd": end,
        "context": {
            "text": context,
            "highlightStart": start - ctx_start,
            "highlightEnd": end - ctx_start,
            "truncatedBefore": ctx_start > 0,
            "truncatedAfter": ctx_end < len(full),
        },
        "active": chunk.active,
    }


@router.get("/chunks/{chunk_id}")
def get_chunk(chunk_id: str, user: CurrentUser, db: Db) -> dict[str, Any]:
    row = db.execute(
        select(Chunk, Document)
        .join(Document, Document.id == Chunk.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == Chunk.kb_id)
        .where(Chunk.id == parse_id(chunk_id, "Chunk"), KnowledgeBase.org_id == user.org_id)
    ).first()
    if row is None:
        raise AppError(
            404, "NOT_FOUND", "This source is no longer available (the document was updated or deleted)"
        )
    return chunk_view(db, row[0], row[1])


def save_feedback(db: Session, message: Message, body: FeedbackIn) -> dict[str, Any]:
    if body.rating not in (1, -1):
        raise AppError(422, "VALIDATION_FAILED", "rating must be 1 or -1")
    if message.role != "assistant":
        raise AppError(422, "VALIDATION_FAILED", "Feedback is only accepted on assistant messages")
    fb = db.scalar(select(Feedback).where(Feedback.message_id == message.id))
    if fb is None:
        fb = Feedback(message_id=message.id, rating=body.rating, comment=body.comment)
        db.add(fb)
    else:
        fb.rating, fb.comment = body.rating, body.comment
    db.commit()
    return {"messageId": str(message.id), "rating": fb.rating, "comment": fb.comment}


@router.post("/messages/{message_id}/feedback")
def feedback(message_id: str, body: FeedbackIn, user: CurrentUser, db: Db) -> dict[str, Any]:
    row = db.execute(
        select(Message, Conversation)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Message.id == parse_id(message_id, "Message"), Conversation.user_id == user.id)
    ).first()
    if row is None:
        raise not_found("Message")
    return save_feedback(db, row[0], body)


def starter_questions(db: Session, kb_id: uuid.UUID, n: int = 4) -> list[str]:
    """Most frequent section headings → questions. With a real LLM the headings are turned
    into natural questions (cached for an hour per KB + chunk count)."""
    rows = db.scalars(
        select(Chunk.heading_path).where(
            Chunk.kb_id == kb_id, Chunk.active.is_(True), Chunk.heading_path != ""
        )
    ).all()
    leaves = Counter(p.split(" > ")[-1] for p in rows)
    top = [h for h, _ in sorted(leaves.items(), key=lambda kv: (-kv[1], kv[0]))[: max(n * 3, 12)]]
    if not top:
        return []
    llm = get_llm()
    if llm.name != "mock":
        key = f"starters:{kb_id}:{len(rows)}"
        cache = get_redis()
        cached = cache.get(key)
        if cached:
            return list(cached.split("\n"))[:n]
        try:
            text = llm.complete(STARTERS_SYSTEM, "\n".join(top), Usage(), 300)
            questions = [q.strip(" -•\t") for q in text.splitlines() if q.strip().endswith("?")][:n]
            if questions:
                cache.set(key, "\n".join(questions), ex=3600)
                return questions
        except ProviderError:
            pass
    picked: list[str] = []
    for h in top:
        if h.lower() in {"overview", "introduction", "summary", "contents"}:
            continue
        q = h if h.endswith("?") else f"What should I know about {lower_first(h)}?"
        picked.append(q)
        if len(picked) == n:
            break
    return picked


@router.get("/kbs/{kb_id}/suggestions")
def suggestions(kb_id: str, user: CurrentUser, db: Db) -> dict[str, list[str]]:
    kb = get_kb_for(db, user, kb_id)
    return {"questions": starter_questions(db, kb.id)}
