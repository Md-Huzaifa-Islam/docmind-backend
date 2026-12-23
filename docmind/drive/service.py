"""Connections, folder browsing, synced folders ("roots") and the sync itself.

Sync is a full listing diff keyed by Drive file id and `version`: new files are downloaded and ingested, a new version
is re-ingested (the pipeline swaps chunk generations atomically), and files that are gone (deleted, trashed, moved out,
root removed) are deleted with their chunks. Unchanged files cost only the listing call.
"""

import contextlib
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from docmind.core.config import get_settings
from docmind.core.errors import AppError
from docmind.core.redis import get_redis
from docmind.db.models import (
    DocStatus,
    Document,
    DriveConnection,
    DriveRoot,
    KnowledgeBase,
    SourceType,
    User,
)
from docmind.db.session import session_scope
from docmind.drive import crypto, google
from docmind.drive.mock import MockDrive
from docmind.drive.types import DriveAuthError, DriveClient, DriveError, DriveItem
from docmind.ingestion import pipeline, storage
from docmind.ingestion.parsers import ParseError, detect

log = logging.getLogger("docmind.drive")

STATE_TTL_S = 600
LOCK_TTL_S = 900


def client_for(conn: DriveConnection) -> DriveClient:
    if conn.provider == "mock":
        return MockDrive()
    if not conn.refresh_token_enc:
        raise DriveAuthError("No Google credentials stored. Reconnect Google Drive.")
    return google.GoogleDrive(crypto.decrypt(conn.refresh_token_enc))


def get_connection(db: Session, kb: KnowledgeBase) -> DriveConnection | None:
    return db.scalar(select(DriveConnection).where(DriveConnection.kb_id == kb.id))


def require_connection(db: Session, kb: KnowledgeBase) -> DriveConnection:
    conn = get_connection(db, kb)
    if conn is None:
        raise AppError(409, "DRIVE_NOT_CONNECTED", "Connect Google Drive first")
    return conn


def roots_of(db: Session, conn: DriveConnection) -> list[DriveRoot]:
    return list(
        db.scalars(select(DriveRoot).where(DriveRoot.connection_id == conn.id).order_by(DriveRoot.created_at))
    )


def _upsert_connection(
    db: Session, kb: KnowledgeBase, user: User, provider: str, email: str, token: str | None
) -> DriveConnection:
    conn = get_connection(db, kb)
    if conn is None:
        conn = DriveConnection(id=uuid.uuid4(), kb_id=kb.id, provider=provider)
        db.add(conn)
    elif conn.account_email and conn.account_email != email:
        # A different Google account: the old folders and files may not be visible to it.
        for root in roots_of(db, conn):
            remove_root(db, kb, root)
    conn.provider = provider
    conn.account_email = email
    conn.refresh_token_enc = crypto.encrypt(token) if token else None
    conn.status, conn.error, conn.created_by = "connected", None, user.id
    db.commit()
    return conn


# ---------- OAuth ----------


def start_connect(db: Session, kb: KnowledgeBase, user: User) -> dict[str, Any]:
    """Mock: connects at once. Google: returns the consent URL; the browser comes back to `finish_oauth`."""
    s = get_settings()
    if s.drive_provider == "mock":
        conn = _upsert_connection(db, kb, user, "mock", MockDrive().account_email(), None)
        return {"connected": True, "redirectUrl": None, "accountEmail": conn.account_email}
    if not s.google_client_id or not s.google_client_secret:
        raise AppError(503, "DRIVE_NOT_CONFIGURED", "Google OAuth isn't configured on this server")
    nonce = secrets.token_urlsafe(24)
    verifier, challenge = google.pkce_pair()
    get_redis().set(f"drive:oauth:{nonce}", verifier, ex=STATE_TTL_S)
    state = jwt.encode(
        {
            "purpose": "drive-connect",
            "kb": str(kb.id),
            "sub": str(user.id),
            "nonce": nonce,
            "exp": datetime.now(UTC) + timedelta(seconds=STATE_TTL_S),
        },
        s.jwt_secret,
        algorithm="HS256",
    )
    return {"connected": False, "redirectUrl": google.consent_url(state, challenge), "accountEmail": None}


def finish_oauth(db: Session, user: User, code: str, state: str) -> KnowledgeBase:
    """Checks the signed, single-use state (same user, same org), exchanges the code and stores the token."""
    try:
        claims = jwt.decode(state, get_settings().jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError as e:
        raise AppError(
            400, "DRIVE_OAUTH_STATE", "This sign-in link expired. Start again from the Sources page."
        ) from e
    if claims.get("purpose") != "drive-connect" or claims.get("sub") != str(user.id):
        raise AppError(400, "DRIVE_OAUTH_STATE", "This sign-in was started by another user")
    verifier = get_redis().getdel(f"drive:oauth:{claims.get('nonce')}")
    if not verifier:
        raise AppError(
            400, "DRIVE_OAUTH_STATE", "This sign-in link was already used. Start again from the Sources page."
        )
    kb = db.scalar(
        select(KnowledgeBase).where(
            KnowledgeBase.id == uuid.UUID(claims["kb"]), KnowledgeBase.org_id == user.org_id
        )
    )
    if kb is None:
        raise AppError(404, "NOT_FOUND", "Knowledge base not found")
    try:
        tokens = google.exchange_code(code, verifier)
    except DriveError as e:
        raise AppError(502, "DRIVE_OAUTH_FAILED", str(e)) from e
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise AppError(
            502,
            "DRIVE_OAUTH_FAILED",
            "Google didn't return a refresh token. Remove DocMind's access in your Google account and connect again.",
        )
    client = google.GoogleDrive.from_access_token(
        refresh, tokens["access_token"], int(tokens.get("expires_in", 3600))
    )
    try:
        email = client.account_email()
    except DriveError as e:
        raise AppError(502, "DRIVE_OAUTH_FAILED", str(e)) from e
    _upsert_connection(db, kb, user, "google", email, refresh)
    return kb


def disconnect(db: Session, kb: KnowledgeBase) -> None:
    """Revokes the grant at Google and removes the connection, its folders and their documents."""
    conn = require_connection(db, kb)
    for root in roots_of(db, conn):
        remove_root(db, kb, root)
    if conn.provider == "google" and conn.refresh_token_enc:
        with contextlib.suppress(crypto.TokenDecryptError):
            google.revoke(crypto.decrypt(conn.refresh_token_enc))
    db.delete(conn)
    db.commit()


# ---------- Browsing and roots ----------


def _client_or_error(db: Session, conn: DriveConnection) -> DriveClient:
    if conn.status == "needs_reconnect":
        raise AppError(409, "DRIVE_RECONNECT", "Google Drive needs to be reconnected")
    return client_for(conn)


def _mark_reconnect(db: Session, conn: DriveConnection, err: DriveAuthError) -> AppError:
    conn.status, conn.error = "needs_reconnect", str(err)
    db.commit()
    return AppError(409, "DRIVE_RECONNECT", str(err))


def browse(db: Session, kb: KnowledgeBase, parent: str) -> dict[str, Any]:
    conn = require_connection(db, kb)
    client = _client_or_error(db, conn)
    try:
        folder = client.get(parent)
        items = client.children(parent)
    except DriveAuthError as e:
        raise _mark_reconnect(db, conn, e) from e
    except DriveError as e:
        raise AppError(404, "DRIVE_NOT_FOUND", str(e)) from e
    if not folder.is_folder:
        raise AppError(422, "VALIDATION_FAILED", "That is a file, not a folder")
    picked = {r.folder_id for r in roots_of(db, conn)}
    return {
        "folder": {"id": folder.id, "name": folder.name},
        "items": [
            {
                "id": i.id,
                "name": i.name,
                "isFolder": i.is_folder,
                "mime": i.mime,
                "supported": i.is_folder or i.unsupported_reason() is None,
                "reason": None if i.is_folder else i.unsupported_reason(),
                "synced": i.id in picked,
            }
            for i in items
        ],
    }


def add_root(db: Session, kb: KnowledgeBase, folder_id: str) -> DriveRoot:
    conn = require_connection(db, kb)
    client = _client_or_error(db, conn)
    try:
        folder = client.get(folder_id)
    except DriveAuthError as e:
        raise _mark_reconnect(db, conn, e) from e
    except DriveError as e:
        raise AppError(404, "DRIVE_NOT_FOUND", str(e)) from e
    if not folder.is_folder:
        raise AppError(422, "VALIDATION_FAILED", "Pick a folder, not a file")
    existing = db.scalar(
        select(DriveRoot).where(DriveRoot.connection_id == conn.id, DriveRoot.folder_id == folder.id)
    )
    if existing:
        return existing
    root = DriveRoot(
        id=uuid.uuid4(),
        connection_id=conn.id,
        folder_id=folder.id,
        name=folder.name,
        status="pending",
        report={},
    )
    db.add(root)
    db.commit()
    return root


def _delete_docs(db: Session, docs: list[Document]) -> int:
    for d in docs:
        kb_id, did = d.kb_id, d.id
        db.delete(d)
        storage.remove_document(kb_id, did)
    return len(docs)


def remove_root(db: Session, kb: KnowledgeBase, root: DriveRoot) -> int:
    """Stops syncing a folder and deletes the documents that came from it."""
    docs = list(
        db.scalars(select(Document).where(Document.kb_id == kb.id, Document.drive_root_id == root.id))
    )
    n = _delete_docs(db, docs)
    db.delete(root)
    db.commit()
    return n


# ---------- Sync ----------


def _walk(client: DriveClient, folder_id: str, limit: int) -> list[DriveItem]:
    """Every file under a folder, breadth first. Folder cycles (shortcuts, multiple parents) are visited once."""
    files: list[DriveItem] = []
    queue, seen = [folder_id], {folder_id}
    while queue:
        for item in client.children(queue.pop(0)):
            if item.is_folder:
                if item.id not in seen:
                    seen.add(item.id)
                    queue.append(item.id)
            else:
                files.append(item)
                if len(files) >= limit * 2:  # enough to fill the limit even with skips
                    return files
    return files


def _ingest(
    db: Session, kb_id: uuid.UUID, root: DriveRoot, item: DriveItem, data: bytes, doc: Document | None
) -> str:
    """Stores the file and starts the pipeline. Returns added | updated | unchanged | a skip reason."""
    filename = item.filename()
    try:
        _, mime = detect(filename, data[:8])
    except ParseError as e:
        return f"skip:{e}"
    content_hash = pipeline.sha256(data)
    if doc is not None and doc.content_hash == content_hash and doc.status == DocStatus.READY:
        # Renamed or touched without a content change: refresh the metadata only.
        doc.external_version, doc.title, doc.uri, doc.drive_root_id = (
            item.version,
            item.name,
            item.web_url,
            root.id,
        )
        db.commit()
        return "unchanged"
    same = db.scalar(
        select(Document).where(
            Document.kb_id == kb_id,
            Document.content_hash == content_hash,
            Document.id != (doc.id if doc else None),
        )
    )
    if same is not None:
        return f"skip:Same content as “{same.title}”, already in this knowledge base"
    outcome = "updated" if doc else "added"
    if doc is None:
        doc = Document(id=uuid.uuid4(), kb_id=kb_id, source_type=SourceType.DRIVE, external_id=item.id)
        db.add(doc)
    doc.title, doc.uri, doc.mime, doc.size_bytes = item.name, item.web_url, mime, len(data)
    doc.content_hash, doc.external_version, doc.drive_root_id = content_hash, item.version, root.id
    doc.storage_path = storage.save(kb_id, doc.id, filename, data)
    run_id = pipeline.prepare_run(doc)
    try:
        db.commit()
    except IntegrityError:  # an upload with the same bytes won a race
        db.rollback()
        return "skip:Same content is already in this knowledge base"
    pipeline.dispatch(doc.id, run_id)
    return outcome


def sync_kb(kb_id: uuid.UUID) -> dict[str, Any]:
    """Syncs every folder of the KB's connection. One sync per KB at a time."""
    lock = f"drive:sync:{kb_id}"
    if not get_redis().set(lock, "1", nx=True, ex=LOCK_TTL_S):
        return {"status": "already_running"}
    try:
        with session_scope() as db:
            return _sync(db, kb_id)
    finally:
        get_redis().delete(lock)


def _sync(db: Session, kb_id: uuid.UUID) -> dict[str, Any]:
    conn = db.scalar(select(DriveConnection).where(DriveConnection.kb_id == kb_id))
    if conn is None:
        return {"status": "not_connected"}
    if conn.status == "needs_reconnect":
        return {"status": "needs_reconnect"}
    limit = get_settings().drive_max_files
    roots = roots_of(db, conn)
    existing = {
        d.external_id: d
        for d in db.scalars(
            select(Document).where(Document.kb_id == kb_id, Document.source_type == SourceType.DRIVE)
        )
    }
    seen: set[str] = set()
    failed_roots: set[uuid.UUID] = set()
    reports: dict[uuid.UUID, dict[str, Any]] = {}
    total = 0
    try:
        client = client_for(conn)
        for root in roots:
            root.status = "syncing"
            db.commit()
            report: dict[str, Any] = {
                "added": 0,
                "updated": 0,
                "unchanged": 0,
                "removed": 0,
                "skipped": [],
                "errors": [],
            }
            reports[root.id] = report
            try:
                files = _walk(client, root.folder_id, limit)
            except DriveAuthError:
                raise
            except DriveError as e:
                failed_roots.add(root.id)
                report["errors"].append({"name": root.name, "error": str(e)})
                root.status, root.report = "error", report
                db.commit()
                continue
            for item in files:
                if item.id in seen:
                    continue  # also under an earlier folder
                reason = item.unsupported_reason()
                if reason:
                    report["skipped"].append({"name": item.name, "reason": reason})
                    continue
                if total >= limit:
                    report["skipped"].append(
                        {"name": item.name, "reason": f"Over the limit of {limit} files per knowledge base"}
                    )
                    continue
                seen.add(item.id)
                total += 1
                doc = existing.get(item.id)
                if (
                    doc is not None
                    and doc.external_version == item.version
                    and doc.status != DocStatus.FAILED
                ):
                    if doc.drive_root_id != root.id:
                        doc.drive_root_id = root.id
                    report["unchanged"] += 1
                    continue
                try:
                    data = client.download(item)
                except DriveAuthError:
                    raise
                except DriveError as e:
                    report["errors"].append({"name": item.name, "error": str(e)})
                    continue
                if not data:
                    report["skipped"].append({"name": item.name, "reason": "File is empty"})
                    continue
                outcome = _ingest(db, kb_id, root, item, data, doc)
                if outcome.startswith("skip:"):
                    report["skipped"].append({"name": item.name, "reason": outcome[5:]})
                else:
                    report[outcome] += 1
            db.commit()
    except DriveAuthError as e:
        conn.status, conn.error = "needs_reconnect", str(e)
        for root in roots:
            if root.status == "syncing":
                root.status = "error"
        db.commit()
        return {"status": "needs_reconnect", "error": str(e)}

    # Files no longer under any synced folder. Folders that failed to list keep their documents.
    gone = [d for ext, d in existing.items() if ext not in seen and d.drive_root_id not in failed_roots]
    for d in gone:
        r = reports.get(d.drive_root_id) if d.drive_root_id else None
        if r is not None:
            r["removed"] += 1
    _delete_docs(db, gone)
    now = datetime.now(UTC)
    for root in roots:
        if root.id not in failed_roots:
            root.status, root.report, root.last_synced_at = "synced", reports[root.id], now
    conn.last_sync_at, conn.error = now, None
    db.commit()
    log.info(
        "drive sync done", extra={"extra_fields": {"kbId": str(kb_id), "files": total, "removed": len(gone)}}
    )
    return {"status": "synced", "roots": {str(k): v for k, v in reports.items()}}


def queue_sync(kb_id: uuid.UUID) -> None:
    from docmind.workers import tasks

    tasks.drive_sync.delay(str(kb_id))


def sync_all() -> int:
    """Periodic: every connected KB."""
    with session_scope() as db:
        ids = list(db.scalars(select(DriveConnection.kb_id).where(DriveConnection.status == "connected")))
    for kb_id in ids:
        queue_sync(kb_id)
    return len(ids)
