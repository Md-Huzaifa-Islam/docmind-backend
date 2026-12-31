"""Google Drive connector: connect, pick folders, sync (add, re-index, remove), errors and org scoping.

Uses the mock Drive (DRIVE_PROVIDER=mock, the default) with Celery running eagerly, so a sync and the
ingestion it starts finish inside the request.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from docmind.db.models import Chunk, Document, SourceType
from docmind.db.session import session_scope
from docmind.drive import service
from docmind.drive.mock import ACCOUNT, STATE
from docmind.drive.types import DriveAuthError
from tests.factories import World, login


@pytest.fixture(autouse=True)
def _fresh_drive() -> Iterator[None]:
    STATE.reset()
    yield
    STATE.reset()


def connect(client: TestClient, h: dict[str, str], kb_id: Any) -> None:
    res = client.post(f"/api/v1/kbs/{kb_id}/drive/connect", headers=h)
    assert res.status_code == 200, res.text
    assert res.json() == {"connected": True, "redirectUrl": None, "accountEmail": ACCOUNT}


def add_root(client: TestClient, h: dict[str, str], kb_id: Any, folder: str) -> dict[str, Any]:
    res = client.post(f"/api/v1/kbs/{kb_id}/drive/roots", json={"folderId": folder}, headers=h)
    assert res.status_code == 201, res.text
    body: dict[str, Any] = res.json()
    return body


def sync(client: TestClient, h: dict[str, str], kb_id: Any) -> dict[str, Any]:
    res = client.post(f"/api/v1/kbs/{kb_id}/drive/sync", headers=h)
    assert res.status_code == 202, res.text
    body: dict[str, Any] = client.get(f"/api/v1/kbs/{kb_id}/drive", headers=h).json()
    return body


def drive_docs(kb_id: Any) -> dict[str, Document]:
    with session_scope() as db:
        docs = db.scalars(
            select(Document).where(Document.kb_id == kb_id, Document.source_type == SourceType.DRIVE)
        )
        return {d.external_id or "": d for d in docs}


def test_connect_pick_folder_and_sync(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    status = client.get(f"/api/v1/kbs/{world.kb_id}/drive", headers=h).json()
    assert status["connected"] is False and status["provider"] == "mock"
    connect(client, h, world.kb_id)

    root = client.get(f"/api/v1/kbs/{world.kb_id}/drive/folders", headers=h).json()
    assert root["folder"]["name"] == "My Drive"
    assert [i["name"] for i in root["items"]] == ["HR (confidential)", "Product docs", "Support playbooks"]

    support = client.get(f"/api/v1/kbs/{world.kb_id}/drive/folders?parent=f-support", headers=h).json()
    sheet = next(i for i in support["items"] if i["id"] == "s-volume")
    assert sheet["supported"] is False and "Sheets" in sheet["reason"]

    # Adding a folder queues a sync, which runs inline in tests.
    status = add_root(client, h, world.kb_id, "f-product")
    [r] = status["roots"]
    assert r["name"] == "Product docs" and r["status"] == "synced"
    assert r["report"]["added"] == 3  # PDF, DOCX and a Google Doc in a subfolder
    assert [s["name"] for s in r["report"]["skipped"]] == ["architecture.png"]
    assert r["documentCount"] == 3

    docs = drive_docs(world.kb_id)
    assert set(docs) == {"p-residency", "w-zapier", "d-salesforce"}
    assert all(d.status.value == "READY" for d in docs.values()), [(d.title, d.error) for d in docs.values()]
    sf = docs["d-salesforce"]
    assert sf.uri == "https://drive.google.com/open?id=d-salesforce"
    assert sf.title == "Salesforce sync: field mapping"
    assert sf.mime == "text/markdown"

    # The chunk view links back to Drive.
    doc = client.get(f"/api/v1/documents/{sf.id}", headers=h).json()
    assert doc["sourceType"] == "DRIVE" and doc["uri"].startswith("https://drive.google.com/")

    # A second sync with nothing changed re-downloads nothing.
    status = sync(client, h, world.kb_id)
    assert status["roots"][0]["report"]["unchanged"] == 3
    assert status["roots"][0]["report"]["added"] == 0


def test_edit_trash_move_and_new_file(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    connect(client, h, world.kb_id)
    add_root(client, h, world.kb_id, "f-support")
    before = drive_docs(world.kb_id)
    assert set(before) == {"d-escalation", "d-holiday"}

    STATE.edit(
        "d-escalation",
        "# Escalation playbook\n\n## Severity\n\nSev 1 now pages the on-call lead within 5 minutes.\n",
    )
    STATE.trash("d-holiday")
    STATE.add(
        "d-new",
        "Refund macros",
        "application/vnd.google-apps.document",
        "f-support",
        "# Refund macros\n\nUse macro R2 for partial refunds.\n",
    )
    status = sync(client, h, world.kb_id)
    report = status["roots"][0]["report"]
    assert (report["added"], report["updated"], report["removed"]) == (1, 1, 1)

    after = drive_docs(world.kb_id)
    assert set(after) == {"d-escalation", "d-new"}
    esc = after["d-escalation"]
    assert esc.id == before["d-escalation"].id and esc.external_version == "2"
    with session_scope() as db:
        texts = [
            c.text
            for c in db.scalars(select(Chunk).where(Chunk.document_id == esc.id, Chunk.active.is_(True)))
        ]
        # The trashed file's chunks are gone with it.
        orphans = db.scalars(select(Chunk).where(Chunk.document_id == before["d-holiday"].id)).all()
    assert any("5 minutes" in t for t in texts)
    assert orphans == []

    # Moving a file out of the synced folder removes it; moving it into another synced folder keeps it.
    STATE.move("d-new", "f-hr")
    report = sync(client, h, world.kb_id)["roots"][0]["report"]
    assert report["removed"] == 1
    assert set(drive_docs(world.kb_id)) == {"d-escalation"}


def test_duplicate_content_and_failed_download(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    connect(client, h, world.kb_id)
    escalation = STATE.files["d-escalation"].content
    STATE.add(
        "d-copy",
        "Copy of Escalation playbook",
        "application/vnd.google-apps.document",
        "f-support",
        escalation,
    )
    STATE.failing.add("d-holiday")
    status = add_root(client, h, world.kb_id, "f-support")
    report = status["roots"][0]["report"]
    assert report["added"] == 1, report
    skipped = {s["name"]: s["reason"] for s in report["skipped"]}
    # Whichever of the two copies is listed second is skipped as a duplicate.
    [(dup, _reason)] = [(n, r) for n, r in skipped.items() if r.startswith("Same content as")]
    assert dup in {"Escalation playbook", "Copy of Escalation playbook"}
    assert [e["name"] for e in report["errors"]] == ["Holiday support hours 2027"]

    # The failing file is retried on the next sync.
    STATE.failing.clear()
    report = sync(client, h, world.kb_id)["roots"][0]["report"]
    assert report["added"] == 1


def test_remove_root_and_disconnect_delete_documents(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    connect(client, h, world.kb_id)
    add_root(client, h, world.kb_id, "f-support")
    status = add_root(client, h, world.kb_id, "f-product")
    assert len(drive_docs(world.kb_id)) == 5
    product = next(r for r in status["roots"] if r["folderId"] == "f-product")

    res = client.delete(f"/api/v1/kbs/{world.kb_id}/drive/roots/{product['id']}", headers=h)
    assert res.status_code == 204
    assert set(drive_docs(world.kb_id)) == {"d-escalation", "d-holiday"}

    res = client.delete(f"/api/v1/kbs/{world.kb_id}/drive", headers=h)
    assert res.status_code == 204
    assert drive_docs(world.kb_id) == {}
    assert client.get(f"/api/v1/kbs/{world.kb_id}/drive", headers=h).json()["connected"] is False


def test_nested_root_does_not_duplicate(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    connect(client, h, world.kb_id)
    add_root(client, h, world.kb_id, "f-product")
    status = add_root(client, h, world.kb_id, "f-integrations")
    assert len(drive_docs(world.kb_id)) == 3
    assert sum(r["documentCount"] for r in status["roots"]) == 3


def test_validation_and_errors(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    res = client.post(f"/api/v1/kbs/{world.kb_id}/drive/roots", json={"folderId": "f-support"}, headers=h)
    assert res.status_code == 409 and res.json()["error"]["code"] == "DRIVE_NOT_CONNECTED"
    connect(client, h, world.kb_id)
    res = client.post(f"/api/v1/kbs/{world.kb_id}/drive/roots", json={"folderId": "d-holiday"}, headers=h)
    assert res.status_code == 422
    res = client.post(f"/api/v1/kbs/{world.kb_id}/drive/roots", json={"folderId": "nope"}, headers=h)
    assert res.status_code == 404
    res = client.get(f"/api/v1/kbs/{world.kb_id}/drive/folders?parent=d-holiday", headers=h)
    assert res.status_code == 422


def test_admin_only_and_org_scoped(client: TestClient, world: World) -> None:
    member = login(client, world.member_email)
    assert client.get(f"/api/v1/kbs/{world.kb_id}/drive", headers=member).status_code == 403
    assert client.post(f"/api/v1/kbs/{world.kb_id}/drive/connect", headers=member).status_code == 403
    other = login(client, world.other_admin_email)
    assert client.get(f"/api/v1/kbs/{world.kb_id}/drive", headers=other).status_code == 404
    assert client.post(f"/api/v1/kbs/{world.kb_id}/drive/sync", headers=other).status_code == 404

    h = login(client, world.admin_email)
    connect(client, h, world.kb_id)
    status = add_root(client, h, world.kb_id, "f-support")
    root_id = status["roots"][0]["id"]
    other = login(client, world.other_admin_email)
    connect(client, other, world.other_kb_id)
    res = client.delete(f"/api/v1/kbs/{world.other_kb_id}/drive/roots/{root_id}", headers=other)
    assert res.status_code == 404


def test_sync_lock_and_auth_failure(
    client: TestClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docmind.core.redis import get_redis

    h = login(client, world.admin_email)
    connect(client, h, world.kb_id)
    add_root(client, h, world.kb_id, "f-support")

    get_redis().set(f"drive:sync:{world.kb_id}", "1", ex=30)
    try:
        assert service.sync_kb(world.kb_id) == {"status": "already_running"}
    finally:
        get_redis().delete(f"drive:sync:{world.kb_id}")

    class Revoked:
        def children(self, folder_id: str) -> list[Any]:
            raise DriveAuthError("Google Drive access was revoked. Reconnect to keep syncing.")

    monkeypatch.setattr(service, "client_for", lambda conn: Revoked())
    assert service.sync_kb(world.kb_id)["status"] == "needs_reconnect"
    status = client.get(f"/api/v1/kbs/{world.kb_id}/drive", headers=h).json()
    assert status["status"] == "needs_reconnect" and "revoked" in status["error"]
    # Documents stay searchable until the owner reconnects or disconnects.
    assert len(drive_docs(world.kb_id)) == 2
    res = client.post(f"/api/v1/kbs/{world.kb_id}/drive/sync", headers=h)
    assert res.status_code == 409


def test_sync_all_queues_connected(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from docmind.db.models import DriveConnection

    with session_scope() as db:
        db.add(DriveConnection(id=uuid.uuid4(), kb_id=world.kb_id, provider="mock", status="connected"))
    queued: list[uuid.UUID] = []
    monkeypatch.setattr(service, "queue_sync", queued.append)
    assert service.sync_all() >= 1
    assert world.kb_id in queued
