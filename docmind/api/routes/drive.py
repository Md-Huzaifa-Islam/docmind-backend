"""Google Drive connector endpoints. All admin-only and scoped to the caller's organization."""

from datetime import datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Response
from fastapi.responses import RedirectResponse
from pydantic import Field

from docmind.api.deps import AdminUser, Db, get_kb_for, parse_id
from docmind.core.config import get_settings
from docmind.core.errors import AppError, not_found
from docmind.core.kb_settings import CamelModel
from docmind.db.models import DriveRoot
from docmind.drive import service

router = APIRouter(tags=["drive"])


class RootOut(CamelModel):
    id: str
    folder_id: str
    name: str
    status: str
    report: dict[str, Any]
    document_count: int
    last_synced_at: datetime | None


class DriveOut(CamelModel):
    provider: str
    connected: bool
    status: str | None = None
    account_email: str | None = None
    error: str | None = None
    last_sync_at: datetime | None = None
    sync_minutes: int
    roots: list[RootOut] = Field(default_factory=list)


class RootIn(CamelModel):
    folder_id: str = Field(min_length=1, max_length=200)


def _status(db: Db, kb_id: str, user: AdminUser) -> DriveOut:
    from sqlalchemy import func, select

    from docmind.db.models import Document

    kb = get_kb_for(db, user, kb_id)
    s = get_settings()
    conn = service.get_connection(db, kb)
    if conn is None:
        return DriveOut(provider=s.drive_provider, connected=False, sync_minutes=s.drive_sync_minutes)
    counts = dict(
        db.execute(
            select(Document.drive_root_id, func.count())
            .where(Document.kb_id == kb.id)
            .group_by(Document.drive_root_id)
        ).all()
    )
    return DriveOut(
        provider=conn.provider,
        connected=True,
        status=conn.status,
        account_email=conn.account_email,
        error=conn.error,
        last_sync_at=conn.last_sync_at,
        sync_minutes=s.drive_sync_minutes,
        roots=[
            RootOut(
                id=str(r.id),
                folder_id=r.folder_id,
                name=r.name,
                status=r.status,
                report=r.report or {},
                document_count=counts.get(r.id, 0),
                last_synced_at=r.last_synced_at,
            )
            for r in service.roots_of(db, conn)
        ],
    )


@router.get("/kbs/{kb_id}/drive", response_model=DriveOut)
def drive_status(kb_id: str, user: AdminUser, db: Db) -> DriveOut:
    return _status(db, kb_id, user)


@router.post("/kbs/{kb_id}/drive/connect")
def connect(kb_id: str, user: AdminUser, db: Db) -> dict[str, Any]:
    """Mock provider: connects at once. Google: returns `redirectUrl`, Google's consent page."""
    return service.start_connect(db, get_kb_for(db, user, kb_id), user)


@router.get("/drive/oauth/callback", response_model=None)
def oauth_callback(
    user: AdminUser, db: Db, code: str | None = None, state: str | None = None, error: str | None = None
) -> RedirectResponse:
    """Google sends the browser here after consent. Errors go back to the app as `?drive=error&message=`."""
    base = get_settings().web_app_url.rstrip("/")
    if error or not code or not state:
        msg = (
            "Google Drive access was not granted"
            if error == "access_denied"
            else "Google sign-in did not finish"
        )
        return RedirectResponse(f"{base}/kbs?drive=error&message={quote(msg)}", status_code=303)
    try:
        kb = service.finish_oauth(db, user, code, state)
    except AppError as e:
        return RedirectResponse(f"{base}/kbs?drive=error&message={quote(e.message)}", status_code=303)
    return RedirectResponse(f"{base}/kbs/{kb.id}/sources?drive=connected", status_code=303)


@router.delete("/kbs/{kb_id}/drive", status_code=204)
def disconnect(kb_id: str, user: AdminUser, db: Db) -> Response:
    """Revokes Google's grant and deletes the synced folders and their documents."""
    service.disconnect(db, get_kb_for(db, user, kb_id))
    return Response(status_code=204)


@router.get("/kbs/{kb_id}/drive/folders")
def browse(kb_id: str, user: AdminUser, db: Db, parent: str = "root") -> dict[str, Any]:
    if len(parent) > 200:
        raise AppError(422, "VALIDATION_FAILED", "Invalid folder id")
    return service.browse(db, get_kb_for(db, user, kb_id), parent)


@router.post("/kbs/{kb_id}/drive/roots", response_model=DriveOut, status_code=201)
def add_root(kb_id: str, body: RootIn, user: AdminUser, db: Db) -> DriveOut:
    """Starts syncing a folder (and everything under it) and queues a sync."""
    kb = get_kb_for(db, user, kb_id)
    service.add_root(db, kb, body.folder_id)
    service.queue_sync(kb.id)
    return _status(db, kb_id, user)


@router.delete("/kbs/{kb_id}/drive/roots/{root_id}", status_code=204)
def remove_root(kb_id: str, root_id: str, user: AdminUser, db: Db) -> Response:
    kb = get_kb_for(db, user, kb_id)
    conn = service.require_connection(db, kb)
    root = db.get(DriveRoot, parse_id(root_id, "Folder"))
    if root is None or root.connection_id != conn.id:
        raise not_found("Folder")
    service.remove_root(db, kb, root)
    return Response(status_code=204)


@router.post("/kbs/{kb_id}/drive/sync", status_code=202)
def sync_now(kb_id: str, user: AdminUser, db: Db) -> dict[str, str]:
    kb = get_kb_for(db, user, kb_id)
    conn = service.require_connection(db, kb)
    if conn.status == "needs_reconnect":
        raise AppError(409, "DRIVE_RECONNECT", "Reconnect Google Drive first")
    service.queue_sync(kb.id)
    return {"status": "queued"}
