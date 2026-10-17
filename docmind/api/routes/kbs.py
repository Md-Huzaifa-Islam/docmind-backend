import re
import uuid
from typing import Any

from fastapi import APIRouter, Response
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from docmind.api.deps import AdminUser, CurrentUser, Db, get_kb_for
from docmind.api.schemas import KbCreate, KbOut, KbUpdate
from docmind.core.errors import AppError
from docmind.core.kb_settings import dump_settings, load_settings
from docmind.core.security import new_public_key
from docmind.db.models import Chunk, DocStatus, Document, KnowledgeBase
from docmind.ingestion import storage

router = APIRouter(tags=["knowledge bases"])


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:60] or "kb"


def _counts(db: Session, kb_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[int, int, int]]:
    if not kb_ids:
        return {}
    docs = db.execute(
        select(
            Document.kb_id,
            func.count(),
            func.sum(case((Document.status == DocStatus.READY, 1), else_=0)),
        )
        .where(Document.kb_id.in_(kb_ids))
        .group_by(Document.kb_id)
    ).all()
    chunks = dict(
        db.execute(
            select(Chunk.kb_id, func.count())
            .where(Chunk.kb_id.in_(kb_ids), Chunk.active.is_(True))
            .group_by(Chunk.kb_id)
        ).all()
    )
    out = {kb_id: (0, 0, int(chunks.get(kb_id, 0))) for kb_id in kb_ids}
    for kb_id, total, ready in docs:
        out[kb_id] = (int(total), int(ready or 0), out[kb_id][2])
    return out


def kb_out(kb: KnowledgeBase, counts: tuple[int, int, int] = (0, 0, 0)) -> KbOut:
    return KbOut(
        id=kb.id,
        name=kb.name,
        slug=kb.slug,
        description=kb.description,
        public_key=kb.public_key,
        settings=load_settings(kb.settings),
        created_at=kb.created_at,
        document_count=counts[0],
        ready_count=counts[1],
        chunk_count=counts[2],
    )


@router.get("/kbs", response_model=list[KbOut])
def list_kbs(user: CurrentUser, db: Db) -> list[KbOut]:
    kbs = db.scalars(
        select(KnowledgeBase).where(KnowledgeBase.org_id == user.org_id).order_by(KnowledgeBase.created_at)
    ).all()
    counts = _counts(db, [k.id for k in kbs])
    return [kb_out(k, counts[k.id]) for k in kbs]


@router.post("/kbs", response_model=KbOut, status_code=201)
def create_kb(body: KbCreate, user: AdminUser, db: Db) -> KbOut:
    base = slugify(body.name)
    slug = base
    n = 2
    while db.scalar(
        select(KnowledgeBase.id).where(KnowledgeBase.org_id == user.org_id, KnowledgeBase.slug == slug)
    ):
        slug = f"{base}-{n}"
        n += 1
    kb = KnowledgeBase(
        org_id=user.org_id,
        name=body.name,
        slug=slug,
        description=body.description,
        public_key=new_public_key(),
        settings=dump_settings(load_settings(None)),
    )
    db.add(kb)
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise AppError(409, "CONFLICT", "A knowledge base with this name already exists") from e
    return kb_out(kb)


@router.get("/kbs/{kb_id}", response_model=KbOut)
def get_kb(kb_id: str, user: CurrentUser, db: Db) -> KbOut:
    kb = get_kb_for(db, user, kb_id)
    return kb_out(kb, _counts(db, [kb.id])[kb.id])


@router.patch("/kbs/{kb_id}", response_model=KbOut)
def update_kb(kb_id: str, body: KbUpdate, user: AdminUser, db: Db) -> KbOut:
    kb = get_kb_for(db, user, kb_id)
    if body.name is not None:
        kb.name = body.name
    if body.description is not None:
        kb.description = body.description
    db.commit()
    return kb_out(kb, _counts(db, [kb.id])[kb.id])


@router.patch("/kbs/{kb_id}/settings", response_model=KbOut)
def update_settings(kb_id: str, body: dict[str, Any], user: AdminUser, db: Db) -> KbOut:
    """Partial update: only the keys sent change; the result is validated as a whole."""
    kb = get_kb_for(db, user, kb_id)
    current = dump_settings(load_settings(kb.settings))
    theme = body.get("widgetTheme")
    if isinstance(theme, dict):
        body = {**body, "widgetTheme": {**current["widgetTheme"], **theme}}
    merged = load_settings({**current, **body})
    kb.settings = dump_settings(merged)
    db.commit()
    return kb_out(kb, _counts(db, [kb.id])[kb.id])


@router.post("/kbs/{kb_id}/rotate-key", response_model=KbOut)
def rotate_public_key(kb_id: str, user: AdminUser, db: Db) -> KbOut:
    """Issues a new widget key; embeds using the old key stop working."""
    kb = get_kb_for(db, user, kb_id)
    kb.public_key = new_public_key()
    db.commit()
    return kb_out(kb, _counts(db, [kb.id])[kb.id])


@router.delete("/kbs/{kb_id}", status_code=204)
def delete_kb(kb_id: str, user: AdminUser, db: Db) -> Response:
    kb = get_kb_for(db, user, kb_id)
    db.delete(kb)
    db.commit()
    storage.remove_kb(kb.id)
    return Response(status_code=204)
