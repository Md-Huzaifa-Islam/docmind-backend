"""Ingestion pipeline: parse → clean → chunk → embed → index.

Each step is a Celery task (see workers/tasks.py) that calls `run_step`. Intermediate
results live in Postgres, so any step can be retried on its own. Rules that keep the
pipeline safe under retries, redelivery and re-uploads:

- A step only runs when the document belongs to the same run (`run_id`) and its status is
  the previous step's status (or its own, when a crashed step is redelivered).
- Every step is idempotent: it overwrites what it produces.
- New chunks are written inactive; `index` swaps generations in one transaction.
"""

import hashlib
import logging
import os
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.orm import Session

from docmind.core.config import get_settings
from docmind.db.models import Chunk, DocStatus, Document, DocumentText, SourceType
from docmind.db.session import session_scope
from docmind.ingestion import storage
from docmind.ingestion.chunker import chunk_document
from docmind.ingestion.cleaner import clean
from docmind.ingestion.parsers import ParseError, detect, guess_title, parse_bytes
from docmind.ingestion.types import Block, CleanedDocument, ParsedDocument, ParsedPage
from docmind.ingestion.urls import fetch
from docmind.llm.embeddings import embedding_input, get_embedder

log = logging.getLogger("docmind.pipeline")

STEPS = ["parse", "clean", "chunk", "embed", "index"]
STATUS = {
    "parse": DocStatus.PARSING,
    "clean": DocStatus.CLEANING,
    "chunk": DocStatus.CHUNKING,
    "embed": DocStatus.EMBEDDING,
    "index": DocStatus.INDEXING,
}
PREVIOUS = {
    "parse": DocStatus.QUEUED,
    "clean": DocStatus.PARSING,
    "chunk": DocStatus.CLEANING,
    "embed": DocStatus.CHUNKING,
    "index": DocStatus.EMBEDDING,
}


class StopPipeline(Exception):
    """Ends the run early without an error (e.g. a refreshed URL whose content is unchanged)."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text_row(db: Session, doc: Document) -> DocumentText:
    row = db.get(DocumentText, doc.id)
    if row is None:
        row = DocumentText(document_id=doc.id)
        db.add(row)
    return row


def _flavor(doc: Document) -> str:
    if doc.mime == "application/pdf":
        return "pdf"
    if doc.mime == "text/plain":
        return "plain"
    return "markdown"


def step_parse(db: Session, doc: Document) -> None:
    if doc.source_type in (SourceType.FILE, SourceType.DRIVE):
        if not doc.storage_path:
            raise ParseError("Uploaded file is missing")
        data = storage.read(doc.storage_path)
        # Drive documents keep their Drive link in `uri`; the stored file name carries the type.
        name = doc.uri if doc.source_type == SourceType.FILE else os.path.basename(doc.storage_path)
        kind, _ = detect(name, data[:8])
        parsed = parse_bytes(kind, data)
    else:
        fetched = fetch(doc.uri)
        content_hash = sha256(fetched.body)
        unchanged = doc.content_hash == content_hash and doc.chunk_count > 0
        other = db.scalar(
            select(Document.id).where(
                Document.kb_id == doc.kb_id, Document.content_hash == content_hash, Document.id != doc.id
            )
        )
        if other is not None:
            raise ParseError("Another document in this knowledge base has exactly the same content")
        doc.content_hash = content_hash
        if unchanged:
            raise StopPipeline("content unchanged")
        ctype = fetched.content_type.split(";")[0].strip().lower()
        if ctype == "application/pdf" or fetched.body.startswith(b"%PDF"):
            parsed, doc.mime = parse_bytes("pdf", fetched.body), "application/pdf"
        elif ctype in ("text/plain", "text/markdown"):
            parsed, doc.mime = parse_bytes("markdown", fetched.body), "text/markdown"
        else:
            parsed, doc.mime = parse_bytes("html", fetched.body, url=fetched.url), "text/html"
        doc.size_bytes = len(fetched.body)
        if doc.title == doc.uri:
            doc.title = guess_title(parsed, doc.uri)
    row = _text_row(db, doc)
    row.pages = [{"page": p.page, "text": p.text} for p in parsed.pages]
    row.raw_text = "\n\n".join(p.text for p in parsed.pages)
    doc.page_count = len(parsed.pages) if doc.mime == "application/pdf" else None


def step_clean(db: Session, doc: Document) -> None:
    row = _text_row(db, doc)
    parsed = ParsedDocument(
        pages=[ParsedPage(p["page"], p["text"]) for p in row.pages],
        flavor=_flavor(doc),  # type: ignore[arg-type]
    )
    cleaned = clean(parsed)
    if not cleaned.text.strip():
        raise ParseError("Document has no text after cleaning")
    row.text = cleaned.text
    row.blocks = [
        {"kind": b.kind, "start": b.start, "end": b.end, "level": b.level, "page": b.page}
        for b in cleaned.blocks
    ]


def step_chunk(db: Session, doc: Document) -> None:
    s = get_settings()
    row = _text_row(db, doc)
    cleaned = CleanedDocument(text=row.text, blocks=[Block(**b) for b in row.blocks])
    specs = chunk_document(cleaned, s.chunk_target_tokens, s.chunk_overlap_tokens)
    if not specs:
        raise ParseError("Document produced no chunks")
    db.execute(delete(Chunk).where(Chunk.document_id == doc.id, Chunk.active.is_(False)))
    db.add_all(
        Chunk(
            document_id=doc.id,
            kb_id=doc.kb_id,
            ordinal=c.ordinal,
            text=c.text,
            token_count=c.token_count,
            page_number=c.page_number,
            heading_path=c.heading_path,
            char_start=c.char_start,
            char_end=c.char_end,
            active=False,
        )
        for c in specs
    )


def step_embed(db: Session, doc: Document) -> None:
    embedder = get_embedder()
    batch = max(1, get_settings().embedding_batch_size)
    chunks = db.scalars(
        select(Chunk).where(Chunk.document_id == doc.id, Chunk.active.is_(False)).order_by(Chunk.ordinal)
    ).all()
    for i in range(0, len(chunks), batch):
        part = chunks[i : i + batch]
        vectors = embedder.embed([embedding_input(c.heading_path, c.text) for c in part])
        for c, v in zip(part, vectors, strict=True):
            c.embedding = v


def step_index(db: Session, doc: Document) -> None:
    pending = db.scalars(
        select(Chunk.id).where(
            Chunk.document_id == doc.id, Chunk.active.is_(False), Chunk.embedding.is_(None)
        )
    ).first()
    if pending is not None:
        raise ParseError("Some chunks have no embedding; re-run the embed step")
    db.execute(delete(Chunk).where(Chunk.document_id == doc.id, Chunk.active.is_(True)))
    result = db.execute(
        update(Chunk).where(Chunk.document_id == doc.id, Chunk.active.is_(False)).values(active=True)
    )
    doc.chunk_count = int(cast("CursorResult[Any]", result).rowcount or 0)


STEP_FUNCS: dict[str, Callable[[Session, Document], None]] = {
    "parse": step_parse,
    "clean": step_clean,
    "chunk": step_chunk,
    "embed": step_embed,
    "index": step_index,
}


def _load(db: Session, doc_id: uuid.UUID, run_id: uuid.UUID, step: str) -> Document | None:
    doc = db.get(Document, doc_id, with_for_update=True)
    if doc is None or doc.run_id != run_id:
        return None
    if doc.status not in (PREVIOUS[step], STATUS[step]):
        return None
    return doc


def run_step(step: str, doc_id: uuid.UUID, run_id: uuid.UUID) -> bool:
    """Runs one step. Returns False when the run is over (failed, stopped or superseded)."""
    with session_scope() as db:
        doc = _load(db, doc_id, run_id, step)
        if doc is None:
            return False
        doc.status = STATUS[step]
    started = time.perf_counter()
    try:
        with session_scope() as db:
            doc = _load(db, doc_id, run_id, step)
            if doc is None:
                return False
            STEP_FUNCS[step](db, doc)
            ms = round((time.perf_counter() - started) * 1000)
            doc.timings = {**(doc.timings or {}), step: ms}
            if step == "index":
                doc.status = DocStatus.READY
                doc.processed_at = datetime.now(UTC)
                doc.error = None
                doc.failed_step = None
        return True
    except StopPipeline:
        with session_scope() as db:
            doc = db.get(Document, doc_id, with_for_update=True)
            if doc is not None and doc.run_id == run_id:
                doc.status = DocStatus.READY
                doc.processed_at = datetime.now(UTC)
                doc.error = None
                doc.failed_step = None
        return False
    except Exception as e:
        log.warning("pipeline step failed", extra={"extra_fields": {"documentId": str(doc_id), "step": step}})
        message = (
            str(e)
            if isinstance(e, ParseError) or e.__class__.__name__ == "UrlError"
            else f"{step} failed: {e}"
        )
        with session_scope() as db:
            doc = db.get(Document, doc_id, with_for_update=True)
            if doc is not None and doc.run_id == run_id:
                doc.status = DocStatus.FAILED
                doc.failed_step = step
                doc.error = message[:1000]
        return False


def prepare_run(doc: Document, from_step: str = "parse") -> uuid.UUID:
    """Gives the document a new run id and the status the first step expects. Commit, then
    call `dispatch`."""
    doc.run_id = uuid.uuid4()
    doc.status = PREVIOUS[from_step]
    doc.error = None
    doc.failed_step = None
    return doc.run_id


def dispatch(doc_id: uuid.UUID, run_id: uuid.UUID, from_step: str = "parse") -> None:
    from celery import chain

    from docmind.workers import tasks

    sigs = [tasks.STEP_TASKS[s].si(str(doc_id), str(run_id)) for s in STEPS[STEPS.index(from_step) :]]
    chain(*sigs).apply_async()
