import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from docmind.api.deps import AdminUser, CurrentUser, Db, get_kb_for, parse_id
from docmind.core.config import get_settings
from docmind.core.errors import AppError, not_found
from docmind.core.kb_settings import CamelModel
from docmind.db.models import DocStatus, Document, KnowledgeBase, SourceType, User
from docmind.ingestion import pipeline, storage
from docmind.ingestion.parsers import ParseError, detect
from docmind.ingestion.urls import UrlError, check_url, expand_sitemap

router = APIRouter(tags=["documents"])

MAX_FILES_PER_REQUEST = 20


class DocumentOut(CamelModel):
    id: uuid.UUID
    kb_id: uuid.UUID
    title: str
    source_type: str
    uri: str
    mime: str
    size_bytes: int
    status: str
    failed_step: str | None
    error: str | None
    page_count: int | None
    chunk_count: int
    timings: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    processed_at: datetime | None


class UploadResult(CamelModel):
    document: DocumentOut | None = None
    filename: str
    outcome: Literal["created", "replaced", "skipped", "rejected"]
    reason: str | None = None


class UrlIn(CamelModel):
    url: str = Field(min_length=8, max_length=2000)
    mode: Literal["page", "sitemap"] = "page"


def doc_out(d: Document) -> DocumentOut:
    return DocumentOut(
        id=d.id,
        kb_id=d.kb_id,
        title=d.title,
        source_type=d.source_type.value,
        uri=d.uri,
        mime=d.mime,
        size_bytes=d.size_bytes,
        status=d.status.value,
        failed_step=d.failed_step,
        error=d.error,
        page_count=d.page_count,
        chunk_count=d.chunk_count,
        timings=d.timings or {},
        created_at=d.created_at,
        updated_at=d.updated_at,
        processed_at=d.processed_at,
    )


def get_document_for(db: Session, user: User, doc_id: str) -> Document:
    doc = db.scalar(
        select(Document)
        .join(KnowledgeBase, KnowledgeBase.id == Document.kb_id)
        .where(Document.id == parse_id(doc_id, "Document"), KnowledgeBase.org_id == user.org_id)
    )
    if doc is None:
        raise not_found("Document")
    return doc


def _read_limited(file: UploadFile, limit: int) -> bytes:
    data = bytearray()
    while chunk := file.file.read(1024 * 1024):
        data.extend(chunk)
        if len(data) > limit:
            raise AppError(
                413, "FILE_TOO_LARGE", f"'{file.filename}' is larger than {limit // (1024 * 1024)} MB"
            )
    return bytes(data)


def _store_upload(db: Session, kb: KnowledgeBase, filename: str, data: bytes, mime: str) -> UploadResult:
    content_hash = pipeline.sha256(data)
    same = db.scalar(select(Document).where(Document.kb_id == kb.id, Document.content_hash == content_hash))
    if same is not None:
        return UploadResult(
            document=doc_out(same),
            filename=filename,
            outcome="skipped",
            reason="Unchanged: same content already uploaded",
        )
    existing = db.scalar(
        select(Document).where(
            Document.kb_id == kb.id, Document.source_type == SourceType.FILE, Document.uri == filename
        )
    )
    outcome: Literal["created", "replaced"] = "replaced" if existing else "created"
    doc = existing or Document(
        id=uuid.uuid4(), kb_id=kb.id, source_type=SourceType.FILE, uri=filename, title=filename
    )
    doc.mime = mime
    doc.size_bytes = len(data)
    doc.content_hash = content_hash
    doc.storage_path = storage.save(kb.id, doc.id, filename, data)
    run_id = pipeline.prepare_run(doc)
    if existing is None:
        db.add(doc)
    try:
        db.commit()
    except IntegrityError:  # a concurrent upload of the same bytes won the race
        db.rollback()
        return UploadResult(
            filename=filename, outcome="skipped", reason="Unchanged: same content already uploaded"
        )
    pipeline.dispatch(doc.id, run_id)
    db.refresh(doc)
    return UploadResult(document=doc_out(doc), filename=filename, outcome=outcome)


@router.post("/kbs/{kb_id}/documents", response_model=list[UploadResult], status_code=202)
def upload_documents(
    kb_id: str, user: AdminUser, db: Db, files: Annotated[list[UploadFile], File()]
) -> list[UploadResult]:
    """Upload PDF, DOCX, MD or TXT files (max 20 MB each). Processing is asynchronous;
    poll the document list for status. Identical content is skipped; a new file with the
    same name replaces the old version."""
    kb = get_kb_for(db, user, kb_id)
    if not files:
        raise AppError(422, "VALIDATION_FAILED", "Attach at least one file")
    if len(files) > MAX_FILES_PER_REQUEST:
        raise AppError(422, "VALIDATION_FAILED", f"Upload at most {MAX_FILES_PER_REQUEST} files at a time")
    limit = get_settings().max_upload_mb * 1024 * 1024
    results: list[UploadResult] = []
    for f in files:
        filename = storage.safe_name(f.filename or "upload")
        data = _read_limited(f, limit)
        try:
            _, mime = detect(filename, data[:8])
        except ParseError as e:
            results.append(UploadResult(filename=filename, outcome="rejected", reason=str(e)))
            continue
        if not data:
            results.append(UploadResult(filename=filename, outcome="rejected", reason="File is empty"))
            continue
        results.append(_store_upload(db, kb, filename, data, mime))
    return results


@router.post("/kbs/{kb_id}/urls", response_model=list[UploadResult], status_code=202)
def add_urls(kb_id: str, body: UrlIn, user: AdminUser, db: Db) -> list[UploadResult]:
    """Add one page, or every page of a sitemap (max 50). Adding a URL that already exists
    refreshes it; unchanged content is detected by hash and skipped."""
    kb = get_kb_for(db, user, kb_id)
    try:
        urls = expand_sitemap(body.url) if body.mode == "sitemap" else [check_url(body.url)]
    except UrlError as e:
        raise AppError(422, "INVALID_URL", str(e)) from e
    results: list[UploadResult] = []
    for url in urls:
        try:
            url = check_url(url)
        except UrlError as e:
            results.append(UploadResult(filename=url, outcome="rejected", reason=str(e)))
            continue
        doc = db.scalar(
            select(Document).where(
                Document.kb_id == kb.id, Document.source_type == SourceType.URL, Document.uri == url
            )
        )
        outcome: Literal["created", "replaced"] = "replaced" if doc else "created"
        if doc is None:
            doc = Document(kb_id=kb.id, source_type=SourceType.URL, uri=url, title=url, mime="text/html")
            db.add(doc)
        run_id = pipeline.prepare_run(doc)
        db.commit()
        pipeline.dispatch(doc.id, run_id)
        db.refresh(doc)
        results.append(UploadResult(document=doc_out(doc), filename=url, outcome=outcome))
    return results


@router.get("/kbs/{kb_id}/documents", response_model=list[DocumentOut])
def list_documents(kb_id: str, user: CurrentUser, db: Db) -> list[DocumentOut]:
    kb = get_kb_for(db, user, kb_id)
    docs = db.scalars(
        select(Document).where(Document.kb_id == kb.id).order_by(Document.created_at.desc())
    ).all()
    return [doc_out(d) for d in docs]


@router.get("/documents/{doc_id}", response_model=DocumentOut)
def get_document(doc_id: str, user: CurrentUser, db: Db) -> DocumentOut:
    return doc_out(get_document_for(db, user, doc_id))


@router.delete("/documents/{doc_id}", status_code=204)
def delete_document(doc_id: str, user: AdminUser, db: Db) -> Response:
    """Deletes the document, its chunks (cascade) and its stored file."""
    doc = get_document_for(db, user, doc_id)
    kb_id, did = doc.kb_id, doc.id
    db.delete(doc)
    db.commit()
    storage.remove_document(kb_id, did)
    return Response(status_code=204)


@router.post("/documents/{doc_id}/retry", response_model=DocumentOut, status_code=202)
def retry_document(doc_id: str, user: AdminUser, db: Db) -> DocumentOut:
    """Restarts a failed document from the step that failed."""
    doc = get_document_for(db, user, doc_id)
    if doc.status != DocStatus.FAILED:
        raise AppError(409, "NOT_FAILED", "Only failed documents can be retried")
    step = doc.failed_step if doc.failed_step in pipeline.STEPS else "parse"
    run_id = pipeline.prepare_run(doc, step)
    db.commit()
    pipeline.dispatch(doc.id, run_id, step)
    db.refresh(doc)
    return doc_out(doc)


@router.get("/documents/{doc_id}/file", response_model=None)
def download_file(doc_id: str, user: CurrentUser, db: Db) -> FileResponse:
    doc = get_document_for(db, user, doc_id)
    if doc.source_type != SourceType.FILE or not doc.storage_path:
        raise AppError(404, "NOT_FOUND", "This document has no stored file (it was added from a URL)")
    return FileResponse(
        doc.storage_path, media_type=doc.mime, filename=doc.uri, content_disposition_type="inline"
    )
