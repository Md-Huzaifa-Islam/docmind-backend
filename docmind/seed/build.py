"""Builds the demo: writes the Northwind docs, ingests them through the real pipeline,
creates the eval set and runs, and generates historical conversations by asking real
questions (answers come from the actual answering pipeline; only timestamps are backdated)."""

import os
import random
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fpdf import FPDF
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from docmind.answering.service import AnswerResult, answer_question
from docmind.core.kb_settings import load_settings
from docmind.db.models import (
    Conversation,
    Document,
    EvalItem,
    EvalRun,
    EvalSet,
    Feedback,
    KnowledgeBase,
    Message,
    SourceType,
)
from docmind.eval.runner import create_run, execute_run
from docmind.ingestion import pipeline, storage
from docmind.ingestion.parsers import detect
from docmind.seed.content import (
    ANSWERABLE,
    DOCS,
    FOLLOW_UPS,
    HISTORY_QUESTIONS,
    NEGATIVE_COMMENTS,
    UNANSWERABLE,
    Doc,
)

FIXED_DATE = datetime(2026, 9, 1, tzinfo=UTC)
FOOTER = "Northwind Software - Help Center"


def render_markdown(doc: Doc) -> str:
    _, _, title, sections = doc
    out = [f"# {title}", ""]
    for heading, paragraphs in sections:
        out += [f"## {heading}", ""]
        for p in paragraphs:
            out += [p, ""]
    return "\n".join(out)


class _Pdf(FPDF):
    def footer(self) -> None:
        self.set_y(-15)
        self.set_font("Helvetica", size=8)
        self.cell(0, 10, f"{FOOTER}    Page {self.page_no()}", align="C")


def render_pdf(doc: Doc) -> bytes:
    """One section per page, so citations point at distinct pages. Fixed metadata dates keep
    the bytes (and therefore the content hash) identical between seed runs."""
    _, _, title, sections = doc
    pdf = _Pdf()
    pdf.set_title(title)
    pdf.set_author("Northwind Software")
    pdf.set_creation_date(FIXED_DATE)
    pdf.set_auto_page_break(auto=True, margin=20)
    for i, (heading, paragraphs) in enumerate(sections):
        pdf.add_page()
        if i == 0:
            pdf.set_font("Helvetica", "B", 20)
            pdf.multi_cell(0, 11, title)
            pdf.ln(4)
        pdf.set_font("Helvetica", "B", 14)
        pdf.multi_cell(0, 8, heading)
        pdf.ln(2)
        pdf.set_font("Helvetica", size=11)
        for p in paragraphs:
            pdf.multi_cell(0, 6, p.replace("`", ""))
            pdf.ln(3)
    return bytes(pdf.output())


def write_docs(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for doc in DOCS:
        path = directory / doc[0]
        data = render_pdf(doc) if doc[1] == "pdf" else render_markdown(doc).encode()
        if not path.exists() or path.read_bytes() != data:
            path.write_bytes(data)
        paths.append(path)
    return paths


def docs_dir() -> Path:
    """`SEED_DOCS_DIR` (default ./seed-docs). Falls back to a temp dir when it is read-only
    (the compose file mounts the committed copy read-only)."""
    preferred = Path(os.environ.get("SEED_DOCS_DIR", "seed-docs"))
    try:
        write_docs(preferred)
        return preferred
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "docmind-seed-docs"
        write_docs(fallback)
        return fallback


def reset_kb(db: Session, kb: KnowledgeBase) -> None:
    db.execute(delete(Conversation).where(Conversation.kb_id == kb.id))
    db.execute(delete(EvalSet).where(EvalSet.kb_id == kb.id))
    db.execute(delete(Document).where(Document.kb_id == kb.id))
    db.commit()
    storage.remove_kb(kb.id)


def ingest_files(db: Session, kb: KnowledgeBase, paths: list[Path]) -> dict[str, uuid.UUID]:
    """Runs every pipeline step in-process (same code the Celery tasks call)."""
    ids: dict[str, uuid.UUID] = {}
    for path in paths:
        data = path.read_bytes()
        _, mime = detect(path.name, data[:8])
        doc = Document(
            id=uuid.uuid4(),
            kb_id=kb.id,
            source_type=SourceType.FILE,
            uri=path.name,
            title=path.name,
            mime=mime,
            size_bytes=len(data),
            content_hash=pipeline.sha256(data),
        )
        doc.storage_path = storage.save(kb.id, doc.id, path.name, data)
        run_id = pipeline.prepare_run(doc)
        db.add(doc)
        db.commit()
        for step in pipeline.STEPS:
            if not pipeline.run_step(step, doc.id, run_id):
                break
        db.refresh(doc)
        if doc.status.value != "READY":
            raise RuntimeError(f"Seeding {path.name} failed at {doc.failed_step}: {doc.error}")
        title = next(d[2] for d in DOCS if d[0] == path.name)
        doc.title = title
        db.commit()
        ids[path.name] = doc.id
    return ids


def build_eval_set(db: Session, kb: KnowledgeBase, doc_ids: dict[str, uuid.UUID]) -> EvalSet:
    eval_set = EvalSet(kb_id=kb.id, name="default")
    db.add(eval_set)
    db.flush()
    for n, (q, a, src) in enumerate(ANSWERABLE):
        db.add(
            EvalItem(
                set_id=eval_set.id,
                ordinal=n,
                question=q,
                expected_answer=a,
                expected_document_id=doc_ids[src],
            )
        )
    for n, q in enumerate(UNANSWERABLE, start=len(ANSWERABLE)):
        db.add(EvalItem(set_id=eval_set.id, ordinal=n, question=q, answerable=False))
    db.commit()
    return eval_set


def run_evals(db: Session, eval_set: EvalSet) -> list[EvalRun]:
    runs = []
    for overrides, label in (
        ({"topK": 3, "hybrid": False}, "baseline: top-k 3 · vector only"),
        ({}, "default: top-k 6 · hybrid"),
    ):
        run = create_run(db, eval_set, overrides, label)
        db.commit()
        runs.append(execute_run(db, run.id))
    return runs


def _consume(gen: object) -> AnswerResult:
    while True:
        try:
            next(gen)  # type: ignore[call-overload]
        except StopIteration as stop:
            result: AnswerResult = stop.value
            return result


def _add_turn(db: Session, conv: Conversation, question: str, result: AnswerResult, at: datetime) -> Message:
    db.add(Message(conversation_id=conv.id, role="user", content=question, created_at=at))
    msg = Message(
        conversation_id=conv.id,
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
        created_at=at + timedelta(seconds=2),
    )
    db.add(msg)
    return msg


def build_history(
    db: Session, kb: KnowledgeBase, user_id: uuid.UUID, conversations: int = 60, seed: int = 7
) -> int:
    rng = random.Random(seed)
    settings = load_settings(kb.settings)
    now = datetime.now(UTC).replace(microsecond=0)
    pool = HISTORY_QUESTIONS + [q for q, _, _ in ANSWERABLE[::3]]
    created = 0
    for i in range(conversations):
        question = pool[i % len(pool)] if i < len(pool) else rng.choice(pool)
        at = now - timedelta(days=rng.randint(0, 29), hours=rng.randint(0, 23), minutes=rng.randint(0, 59))
        widget = rng.random() < 0.3
        conv = Conversation(
            kb_id=kb.id,
            user_id=None if widget else user_id,
            anon_id=f"anon_seed_{rng.randrange(10**8):08d}" if widget else None,
            channel="widget" if widget else "app",
            title=question[:60],
            created_at=at,
            updated_at=at,
        )
        db.add(conv)
        db.flush()
        result = _consume(answer_question(db, kb.id, settings, question))
        db.commit()
        msg = _add_turn(db, conv, question, result, at)
        follow = FOLLOW_UPS.get(question)
        if follow:
            later = at + timedelta(minutes=1)
            r2 = _consume(
                answer_question(
                    db, kb.id, settings, follow, [("user", question), ("assistant", result.answer)]
                )
            )
            db.commit()
            _add_turn(db, conv, follow, r2, later)
            conv.updated_at = later
        db.flush()
        roll = rng.random()
        if result.refused and roll < 0.5:
            db.add(
                Feedback(
                    message_id=msg.id,
                    rating=-1,
                    comment=rng.choice(NEGATIVE_COMMENTS) or None,
                    created_at=at + timedelta(minutes=2),
                )
            )
        elif not result.refused and roll < 0.45:
            db.add(Feedback(message_id=msg.id, rating=1, created_at=at + timedelta(minutes=2)))
        elif not result.refused and roll < 0.52:
            db.add(
                Feedback(
                    message_id=msg.id,
                    rating=-1,
                    comment=rng.choice(NEGATIVE_COMMENTS) or None,
                    created_at=at + timedelta(minutes=2),
                )
            )
        db.commit()
        created += 1
    return created


def seed_all(db: Session, kb: KnowledgeBase, user_id: uuid.UUID, history: bool = True) -> dict[str, object]:
    reset_kb(db, kb)
    paths = write_docs_for_seed()
    doc_ids = ingest_files(db, kb, paths)
    eval_set = build_eval_set(db, kb, doc_ids)
    runs = run_evals(db, eval_set)
    conversations = build_history(db, kb, user_id) if history else 0
    chunks = sum(d.chunk_count for d in db.scalars(select(Document).where(Document.kb_id == kb.id)))
    return {"documents": len(doc_ids), "chunks": chunks, "evalRuns": runs, "conversations": conversations}


def write_docs_for_seed() -> list[Path]:
    directory = docs_dir()
    return [directory / d[0] for d in DOCS]
