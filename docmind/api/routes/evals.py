import csv
import io
import uuid
from typing import Any

from fastapi import APIRouter, File, Response, UploadFile
from pydantic import Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from docmind.api.deps import AdminUser, Db, get_kb_for, parse_id
from docmind.core.errors import AppError, not_found
from docmind.core.kb_settings import CamelModel
from docmind.db.models import Document, EvalItem, EvalResult, EvalRun, EvalSet, KnowledgeBase, RunStatus, User
from docmind.eval.generate import generate_candidates
from docmind.eval.runner import create_run

router = APIRouter(tags=["evals"])

MAX_ITEMS = 500


class EvalSetIn(CamelModel):
    name: str = Field(min_length=1, max_length=120)


class EvalItemIn(CamelModel):
    question: str = Field(min_length=3, max_length=1000)
    expected_answer: str = Field(default="", max_length=4000)
    expected_document_id: uuid.UUID | None = None
    answerable: bool = True


class EvalItemPatch(CamelModel):
    question: str | None = Field(default=None, min_length=3, max_length=1000)
    expected_answer: str | None = Field(default=None, max_length=4000)
    expected_document_id: uuid.UUID | None = None
    clear_expected_document: bool = False
    answerable: bool | None = None


class GenerateIn(CamelModel):
    count: int = Field(default=30, ge=1, le=100)


class RunIn(CamelModel):
    label: str = Field(default="", max_length=120)
    top_k: int | None = Field(default=None, ge=1, le=20)
    hybrid: bool | None = None
    threshold: float | None = Field(default=None, ge=0, le=1)


def _set_for(db: Session, user: User, set_id: str) -> EvalSet:
    s = db.scalar(
        select(EvalSet)
        .join(KnowledgeBase, KnowledgeBase.id == EvalSet.kb_id)
        .where(EvalSet.id == parse_id(set_id, "Eval set"), KnowledgeBase.org_id == user.org_id)
    )
    if s is None:
        raise not_found("Eval set")
    return s


def _item_for(db: Session, user: User, item_id: str) -> EvalItem:
    item = db.scalar(
        select(EvalItem)
        .join(EvalSet, EvalSet.id == EvalItem.set_id)
        .join(KnowledgeBase, KnowledgeBase.id == EvalSet.kb_id)
        .where(EvalItem.id == parse_id(item_id, "Eval item"), KnowledgeBase.org_id == user.org_id)
    )
    if item is None:
        raise not_found("Eval item")
    return item


def _run_for(db: Session, user: User, run_id: str) -> tuple[EvalRun, EvalSet]:
    row = db.execute(
        select(EvalRun, EvalSet)
        .join(EvalSet, EvalSet.id == EvalRun.set_id)
        .join(KnowledgeBase, KnowledgeBase.id == EvalSet.kb_id)
        .where(EvalRun.id == parse_id(run_id, "Eval run"), KnowledgeBase.org_id == user.org_id)
    ).first()
    if row is None:
        raise not_found("Eval run")
    return row[0], row[1]


def _check_document(db: Session, kb_id: uuid.UUID, doc_id: uuid.UUID | None) -> None:
    if (
        doc_id is not None
        and db.scalar(select(Document.id).where(Document.id == doc_id, Document.kb_id == kb_id)) is None
    ):
        raise AppError(
            422, "VALIDATION_FAILED", "expectedDocumentId is not a document of this knowledge base"
        )


def run_json(run: EvalRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "setId": str(run.set_id),
        "label": run.label,
        "status": run.status.value,
        "config": run.config_snapshot,
        "metrics": run.metrics,
        "error": run.error,
        "createdAt": run.created_at.isoformat(),
        "finishedAt": run.finished_at.isoformat() if run.finished_at else None,
    }


def item_json(item: EvalItem, titles: dict[uuid.UUID, str]) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "ordinal": item.ordinal,
        "question": item.question,
        "expectedAnswer": item.expected_answer,
        "expectedDocumentId": str(item.expected_document_id) if item.expected_document_id else None,
        "expectedDocumentTitle": titles.get(item.expected_document_id) if item.expected_document_id else None,
        "answerable": item.answerable,
    }


def _titles(db: Session, kb_id: uuid.UUID) -> dict[uuid.UUID, str]:
    return dict(db.execute(select(Document.id, Document.title).where(Document.kb_id == kb_id)).all())


def _next_ordinal(db: Session, set_id: uuid.UUID) -> int:
    return (
        int(
            db.scalar(select(func.coalesce(func.max(EvalItem.ordinal), -1)).where(EvalItem.set_id == set_id))
            or 0
        )
        + 1
    )


def _count(db: Session, set_id: uuid.UUID) -> int:
    return int(db.scalar(select(func.count()).select_from(EvalItem).where(EvalItem.set_id == set_id)) or 0)


# --- sets -------------------------------------------------------------------------


@router.get("/kbs/{kb_id}/eval-sets")
def list_sets(kb_id: str, user: AdminUser, db: Db) -> list[dict[str, Any]]:
    kb = get_kb_for(db, user, kb_id)
    sets = db.scalars(select(EvalSet).where(EvalSet.kb_id == kb.id).order_by(EvalSet.created_at)).all()
    out = []
    for s in sets:
        counts = db.execute(
            select(func.count(), func.count().filter(EvalItem.answerable.is_(True))).where(
                EvalItem.set_id == s.id
            )
        ).one()
        last = db.scalar(
            select(EvalRun).where(EvalRun.set_id == s.id).order_by(EvalRun.created_at.desc()).limit(1)
        )
        out.append(
            {
                "id": str(s.id),
                "name": s.name,
                "itemCount": counts[0],
                "answerableCount": counts[1],
                "createdAt": s.created_at.isoformat(),
                "lastRun": run_json(last) if last else None,
            }
        )
    return out


@router.post("/kbs/{kb_id}/eval-sets", status_code=201)
def create_set(kb_id: str, body: EvalSetIn, user: AdminUser, db: Db) -> dict[str, Any]:
    kb = get_kb_for(db, user, kb_id)
    s = EvalSet(kb_id=kb.id, name=body.name.strip())
    db.add(s)
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise AppError(409, "CONFLICT", "An eval set with this name already exists") from e
    return {
        "id": str(s.id),
        "name": s.name,
        "itemCount": 0,
        "answerableCount": 0,
        "createdAt": s.created_at.isoformat(),
        "lastRun": None,
    }


@router.get("/eval-sets/{set_id}")
def get_set(set_id: str, user: AdminUser, db: Db) -> dict[str, Any]:
    s = _set_for(db, user, set_id)
    items = db.scalars(
        select(EvalItem).where(EvalItem.set_id == s.id).order_by(EvalItem.ordinal, EvalItem.created_at)
    ).all()
    titles = _titles(db, s.kb_id)
    return {
        "id": str(s.id),
        "kbId": str(s.kb_id),
        "name": s.name,
        "items": [item_json(i, titles) for i in items],
    }


@router.patch("/eval-sets/{set_id}")
def rename_set(set_id: str, body: EvalSetIn, user: AdminUser, db: Db) -> dict[str, Any]:
    s = _set_for(db, user, set_id)
    s.name = body.name.strip()
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise AppError(409, "CONFLICT", "An eval set with this name already exists") from e
    return {"id": str(s.id), "name": s.name}


@router.delete("/eval-sets/{set_id}", status_code=204)
def delete_set(set_id: str, user: AdminUser, db: Db) -> Response:
    db.delete(_set_for(db, user, set_id))
    db.commit()
    return Response(status_code=204)


# --- items ------------------------------------------------------------------------


@router.post("/eval-sets/{set_id}/items", status_code=201)
def add_item(set_id: str, body: EvalItemIn, user: AdminUser, db: Db) -> dict[str, Any]:
    s = _set_for(db, user, set_id)
    if _count(db, s.id) >= MAX_ITEMS:
        raise AppError(422, "TOO_MANY_ITEMS", f"An eval set holds at most {MAX_ITEMS} questions")
    _check_document(db, s.kb_id, body.expected_document_id)
    item = EvalItem(
        set_id=s.id,
        ordinal=_next_ordinal(db, s.id),
        question=body.question.strip(),
        expected_answer=body.expected_answer.strip(),
        expected_document_id=body.expected_document_id if body.answerable else None,
        answerable=body.answerable,
    )
    db.add(item)
    db.commit()
    return item_json(item, _titles(db, s.kb_id))


@router.patch("/eval-items/{item_id}")
def update_item(item_id: str, body: EvalItemPatch, user: AdminUser, db: Db) -> dict[str, Any]:
    item = _item_for(db, user, item_id)
    s = db.get(EvalSet, item.set_id)
    assert s is not None
    if body.question is not None:
        item.question = body.question.strip()
    if body.expected_answer is not None:
        item.expected_answer = body.expected_answer.strip()
    if body.expected_document_id is not None:
        _check_document(db, s.kb_id, body.expected_document_id)
        item.expected_document_id = body.expected_document_id
    if body.clear_expected_document:
        item.expected_document_id = None
    if body.answerable is not None:
        item.answerable = body.answerable
        if not body.answerable:
            item.expected_document_id = None
    db.commit()
    return item_json(item, _titles(db, s.kb_id))


@router.delete("/eval-items/{item_id}", status_code=204)
def delete_item(item_id: str, user: AdminUser, db: Db) -> Response:
    db.delete(_item_for(db, user, item_id))
    db.commit()
    return Response(status_code=204)


@router.post("/eval-sets/{set_id}/import")
def import_csv(set_id: str, user: AdminUser, db: Db, file: UploadFile = File()) -> dict[str, Any]:
    """CSV columns: `question` (required), `expected_answer`, `expected_source` (document title
    or file name/URL), `answerable` (true/false, default true). Valid rows are added; each
    invalid row is reported with its line number."""
    s = _set_for(db, user, set_id)
    raw = file.file.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise AppError(413, "FILE_TOO_LARGE", "CSV must be under 1 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise AppError(422, "INVALID_CSV", "CSV must be UTF-8") from e
    reader = csv.DictReader(io.StringIO(text))
    fields = {(f or "").strip().lower() for f in reader.fieldnames or []}
    if "question" not in fields:
        raise AppError(422, "INVALID_CSV", "CSV needs a 'question' column")
    docs = db.execute(
        select(Document.id, Document.title, Document.uri).where(Document.kb_id == s.kb_id)
    ).all()
    lookup: dict[str, uuid.UUID] = {}
    for d in docs:
        lookup[d.title.strip().lower()] = d.id
        lookup[d.uri.strip().lower()] = d.id
    ordinal = _next_ordinal(db, s.id)
    existing = _count(db, s.id)
    imported, errors = 0, []
    for line, row in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        question = row.get("question", "")
        if len(question) < 3:
            errors.append({"line": line, "message": "question is missing"})
            continue
        answerable = row.get("answerable", "true").lower() not in ("false", "no", "0", "n")
        source = row.get("expected_source", "").lower()
        doc_id = lookup.get(source) if source else None
        if source and doc_id is None:
            errors.append(
                {
                    "line": line,
                    "message": f"expected_source '{row.get('expected_source')}' matches no document",
                }
            )
            continue
        if existing + imported >= MAX_ITEMS:
            errors.append({"line": line, "message": f"set is full ({MAX_ITEMS} questions)"})
            break
        db.add(
            EvalItem(
                set_id=s.id,
                ordinal=ordinal + imported,
                question=question[:1000],
                expected_answer=row.get("expected_answer", "")[:4000],
                expected_document_id=doc_id if answerable else None,
                answerable=answerable,
            )
        )
        imported += 1
    db.commit()
    return {"imported": imported, "errors": errors}


@router.post("/eval-sets/{set_id}/generate", status_code=201)
def generate(set_id: str, body: GenerateIn, user: AdminUser, db: Db) -> dict[str, Any]:
    """Appends up to `count` candidate questions built from the documents, for review."""
    s = _set_for(db, user, set_id)
    room = MAX_ITEMS - _count(db, s.id)
    candidates = generate_candidates(db, s.kb_id, min(body.count, max(room, 0)))
    existing = {q.lower() for q in db.scalars(select(EvalItem.question).where(EvalItem.set_id == s.id))}
    ordinal = _next_ordinal(db, s.id)
    added: list[EvalItem] = []
    for c in candidates:
        if c.question.lower() in existing:
            continue
        item = EvalItem(
            set_id=s.id,
            ordinal=ordinal + len(added),
            question=c.question,
            expected_answer=c.expected_answer,
            expected_document_id=c.document_id,
            answerable=True,
        )
        db.add(item)
        added.append(item)
    db.commit()
    titles = _titles(db, s.kb_id)
    return {"added": len(added), "items": [item_json(i, titles) for i in added]}


# --- runs -------------------------------------------------------------------------


@router.post("/eval-sets/{set_id}/runs", status_code=202)
def start_run(set_id: str, body: RunIn, user: AdminUser, db: Db) -> dict[str, Any]:
    s = _set_for(db, user, set_id)
    if _count(db, s.id) == 0:
        raise AppError(422, "EMPTY_SET", "Add questions to the eval set before running it")
    running = db.scalar(
        select(EvalRun.id).where(
            EvalRun.set_id == s.id,
            or_(EvalRun.status == RunStatus.QUEUED, EvalRun.status == RunStatus.RUNNING),
        )
    )
    if running is not None:
        raise AppError(409, "RUN_IN_PROGRESS", "A run of this set is already in progress")
    run = create_run(
        db, s, {"topK": body.top_k, "hybrid": body.hybrid, "threshold": body.threshold}, body.label
    )
    db.commit()
    from docmind.workers.tasks import run_eval

    run_eval.delay(str(run.id))
    db.refresh(run)
    return run_json(run)


@router.get("/eval-sets/{set_id}/runs")
def list_runs(set_id: str, user: AdminUser, db: Db) -> list[dict[str, Any]]:
    s = _set_for(db, user, set_id)
    runs = db.scalars(
        select(EvalRun).where(EvalRun.set_id == s.id).order_by(EvalRun.created_at.desc()).limit(100)
    ).all()
    return [run_json(r) for r in runs]


def _results(db: Session, run: EvalRun) -> list[dict[str, Any]]:
    rows = db.execute(
        select(EvalResult, EvalItem)
        .join(EvalItem, EvalItem.id == EvalResult.item_id)
        .where(EvalResult.run_id == run.id)
        .order_by(EvalItem.ordinal)
    ).all()
    eval_set = db.get(EvalSet, run.set_id)
    titles = _titles(db, eval_set.kb_id) if eval_set else {}
    out = []
    for r, item in rows:
        out.append(
            {
                "id": str(r.id),
                "item": item_json(item, titles),
                "answer": r.answer,
                "citations": r.citations,
                "refused": r.refused,
                "hit": r.hit,
                "correctness": r.correctness,
                "faithfulness": r.faithfulness,
                "refusedCorrectly": r.refused_correctly,
                "latencyMs": r.latency_ms,
                "tokensIn": r.tokens_in,
                "tokensOut": r.tokens_out,
                "retrievedChunkIds": r.retrieved_chunk_ids,
                "debug": r.debug,
            }
        )
    return out


@router.get("/eval-runs/compare")
def compare_runs(a: str, b: str, user: AdminUser, db: Db) -> dict[str, Any]:
    """Two runs side by side: both configs and metrics, the metric deltas (b − a) and
    per-question outcomes for questions present in both runs."""
    run_a, set_a = _run_for(db, user, a)
    run_b, set_b = _run_for(db, user, b)
    if set_a.kb_id != set_b.kb_id:
        raise AppError(422, "VALIDATION_FAILED", "Runs must belong to the same knowledge base")
    ra = {x["item"]["id"]: x for x in _results(db, run_a)}
    rb = {x["item"]["id"]: x for x in _results(db, run_b)}
    keys = (
        "hitAtK",
        "correctness",
        "faithfulness",
        "refusalAccuracy",
        "falseRefusalRate",
        "latencyP50Ms",
        "latencyP95Ms",
        "costUsd",
    )
    delta = {}
    for k in keys:
        va, vb = (run_a.metrics or {}).get(k), (run_b.metrics or {}).get(k)
        delta[k] = (
            round(vb - va, 4) if isinstance(va, (int, float)) and isinstance(vb, (int, float)) else None
        )
    items = []
    for item_id, x in ra.items():
        y = rb.get(item_id)
        if y is None:
            continue
        fields = ("answer", "refused", "hit", "correctness", "faithfulness", "latencyMs", "citations")
        items.append(
            {
                "item": x["item"],
                "a": {f: x[f] for f in fields},
                "b": {f: y[f] for f in fields},
                "changed": (x["hit"], x["refused"], x["correctness"])
                != (y["hit"], y["refused"], y["correctness"]),
            }
        )
    return {"a": run_json(run_a), "b": run_json(run_b), "delta": delta, "items": items}


@router.get("/eval-runs/{run_id}")
def get_run(run_id: str, user: AdminUser, db: Db) -> dict[str, Any]:
    run, eval_set = _run_for(db, user, run_id)
    return {
        **run_json(run),
        "setName": eval_set.name,
        "kbId": str(eval_set.kb_id),
        "results": _results(db, run),
    }
