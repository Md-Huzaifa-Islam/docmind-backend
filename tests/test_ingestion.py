import http.server
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from docmind.core.config import get_settings
from docmind.db.models import Chunk, DocStatus, Document
from docmind.db.session import session_scope
from docmind.ingestion import pipeline
from docmind.llm import embeddings
from tests.factories import World, login
from tests.fixtures import REFUND_MD, make_docx, make_pdf


def upload(
    client: TestClient, h: dict[str, str], kb_id: Any, *files: tuple[str, bytes]
) -> list[dict[str, Any]]:
    res = client.post(
        f"/api/v1/kbs/{kb_id}/documents",
        files=[("files", (name, data, "application/octet-stream")) for name, data in files],
        headers=h,
    )
    assert res.status_code == 202, res.text
    body: list[dict[str, Any]] = res.json()
    return body


def chunks_of(doc_id: str, active: bool = True) -> list[Chunk]:
    with session_scope() as db:
        return list(
            db.scalars(
                select(Chunk)
                .where(Chunk.document_id == uuid.UUID(doc_id), Chunk.active.is_(active))
                .order_by(Chunk.ordinal)
            ).all()
        )


def test_markdown_upload_runs_full_pipeline(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    [r] = upload(client, h, world.kb_id, ("refunds.md", REFUND_MD.encode()))
    assert r["outcome"] == "created"
    doc = client.get(f"/api/v1/documents/{r['document']['id']}", headers=h).json()
    assert doc["status"] == "READY", doc
    assert doc["chunkCount"] == 2
    assert set(doc["timings"]) == {"parse", "clean", "chunk", "embed", "index"}
    chunks = chunks_of(doc["id"])
    assert [c.heading_path for c in chunks] == ["Refund Policy > Refund window", "Refund Policy > Exceptions"]
    assert all(c.embedding is not None and len(c.embedding) == 384 for c in chunks)
    # Full-text index is populated by the generated column.
    with session_scope() as db:
        hits = db.scalar(
            text(
                "SELECT count(*) FROM chunks WHERE document_id = :d AND tsv @@ plainto_tsquery('english', 'prorated credit')"
            ),
            {"d": doc["id"]},
        )
    assert hits == 1


def test_same_content_is_skipped_and_same_name_replaces(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    [first] = upload(client, h, world.kb_id, ("policy.md", REFUND_MD.encode()))
    [again] = upload(client, h, world.kb_id, ("copy-of-policy.md", REFUND_MD.encode()))
    assert again["outcome"] == "skipped" and again["document"]["id"] == first["document"]["id"]

    old_ids = {c.id for c in chunks_of(first["document"]["id"])}
    changed = REFUND_MD.replace("30 days", "45 days")
    [replaced] = upload(client, h, world.kb_id, ("policy.md", changed.encode()))
    assert replaced["outcome"] == "replaced" and replaced["document"]["id"] == first["document"]["id"]
    new_chunks = chunks_of(first["document"]["id"])
    assert new_chunks and not old_ids & {c.id for c in new_chunks}
    assert "45 days" in new_chunks[0].text
    assert chunks_of(first["document"]["id"], active=False) == []


def test_pdf_pages_and_docx_headings(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    pdf = make_pdf(
        [
            (
                "SSO Setup Guide",
                ["Single sign-on works with Okta and Azure AD.", "Admins enable SSO in Settings."],
            ),
            ("SCIM Provisioning", ["SCIM keeps users in sync with your identity provider."]),
        ],
        title="SSO Setup Guide",
    )
    docx = make_docx(
        "Integrations",
        [("Slack", ["Connect Slack from the Integrations page."]), ("Jira", ["Jira sync runs hourly."])],
    )
    r_pdf, r_docx = upload(client, h, world.kb_id, ("sso.pdf", pdf), ("integrations.docx", docx))
    pdf_doc = client.get(f"/api/v1/documents/{r_pdf['document']['id']}", headers=h).json()
    assert pdf_doc["status"] == "READY" and pdf_doc["pageCount"] == 2 and pdf_doc["mime"] == "application/pdf"
    pages = [(c.page_number, c.heading_path) for c in chunks_of(pdf_doc["id"])]
    assert pages == [(1, "SSO Setup Guide"), (2, "SSO Setup Guide > SCIM Provisioning")]
    docx_chunks = chunks_of(r_docx["document"]["id"])
    assert [c.heading_path for c in docx_chunks] == ["Integrations > Slack", "Integrations > Jira"]


def test_rejects_unsupported_mismatched_and_oversized_files(
    client: TestClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = login(client, world.admin_email)
    results = upload(
        client, h, world.kb_id, ("evil.exe", b"MZ..."), ("fake.pdf", b"hello"), ("empty.txt", b"")
    )
    assert [r["outcome"] for r in results] == ["rejected", "rejected", "rejected"]
    monkeypatch.setattr(get_settings(), "max_upload_mb", 1)
    res = client.post(
        f"/api/v1/kbs/{world.kb_id}/documents",
        files=[("files", ("big.txt", b"a " * 600_000, "text/plain"))],
        headers=h,
    )
    assert res.status_code == 413


def test_corrupt_pdf_fails_with_visible_error(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    [r] = upload(client, h, world.kb_id, ("broken.pdf", b"%PDF-1.4 this is not really a pdf"))
    doc = client.get(f"/api/v1/documents/{r['document']['id']}", headers=h).json()
    assert doc["status"] == "FAILED" and doc["failedStep"] == "parse"
    assert doc["error"]


def test_failed_step_is_retried_from_that_step(
    client: TestClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = login(client, world.admin_email)
    real = embeddings.get_embedder()

    class Flaky:
        name, model, dim = "flaky", "flaky", real.dim

        def embed(self, texts: list[str]) -> list[list[float]]:
            raise embeddings.ProviderError("rate limited")

    monkeypatch.setattr(pipeline, "get_embedder", lambda: Flaky())
    [r] = upload(client, h, world.kb_id, ("flaky.md", b"# Flaky\n\nThis document fails to embed once."))
    doc = client.get(f"/api/v1/documents/{r['document']['id']}", headers=h).json()
    assert doc["status"] == "FAILED" and doc["failedStep"] == "embed" and "rate limited" in doc["error"]
    assert chunks_of(doc["id"]) == []

    monkeypatch.setattr(pipeline, "get_embedder", lambda: real)
    res = client.post(f"/api/v1/documents/{doc['id']}/retry", headers=h)
    assert res.status_code == 202
    doc = client.get(f"/api/v1/documents/{doc['id']}", headers=h).json()
    assert doc["status"] == "READY" and doc["chunkCount"] == 1 and doc["error"] is None
    assert client.post(f"/api/v1/documents/{doc['id']}/retry", headers=h).status_code == 409


def test_superseded_run_does_nothing(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    [r] = upload(client, h, world.kb_id, ("runs.md", b"# Runs\n\nA document about pipeline runs."))
    doc_id = uuid.UUID(r["document"]["id"])
    stale_run = uuid.uuid4()
    assert pipeline.run_step("parse", doc_id, stale_run) is False
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        assert doc is not None and doc.status == DocStatus.READY


def test_delete_removes_chunks_and_file(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    [r] = upload(client, h, world.kb_id, ("delete-me.md", b"# Gone\n\nThis will be deleted."))
    doc_id = r["document"]["id"]
    assert client.get(f"/api/v1/documents/{doc_id}/file", headers=h).status_code == 200
    assert client.delete(f"/api/v1/documents/{doc_id}", headers=h).status_code == 204
    with session_scope() as db:
        assert (
            db.scalar(select(func.count()).select_from(Chunk).where(Chunk.document_id == uuid.UUID(doc_id)))
            == 0
        )
    assert client.get(f"/api/v1/documents/{doc_id}", headers=h).status_code == 404


def test_documents_are_scoped_to_the_organization(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    [r] = upload(client, h, world.kb_id, ("private.md", b"# Private\n\nOrg-only content."))
    other = login(client, world.other_admin_email)
    doc_id = r["document"]["id"]
    assert client.get(f"/api/v1/documents/{doc_id}", headers=other).status_code == 404
    assert client.delete(f"/api/v1/documents/{doc_id}", headers=other).status_code == 404
    assert client.get(f"/api/v1/kbs/{world.kb_id}/documents", headers=other).status_code == 404
    member = login(client, world.member_email)
    assert client.delete(f"/api/v1/documents/{doc_id}", headers=member).status_code == 403


# --- URLs -------------------------------------------------------------------------

PAGES = {
    "/help/billing": b"<html><head><title>Billing FAQ</title></head><body><article><h1>Billing FAQ</h1>"
    b"<p>Invoices are emailed on the first day of each month to the billing contact.</p>"
    b"<p>You can download past invoices from the Billing page at any time.</p></article></body></html>",
    "/help/api": b"<html><head><title>API Keys</title></head><body><article><h1>API Keys</h1>"
    b"<p>Create API keys under Settings, then API. Keys can be rotated without downtime.</p>"
    b"<p>Each key is scoped to a single workspace and can be revoked instantly.</p></article></body></html>",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/sitemap.xml":
            host = f"http://127.0.0.1:{self.server.server_address[1]}"
            locs = "".join(f"<url><loc>{host}{p}</loc></url>" for p in PAGES)
            body = f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'
            self._send(200, body.encode(), "application/xml")
        elif self.path in PAGES:
            self._send(200, PAGES[self.path], "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(get_settings(), "allow_private_urls", True)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_sitemap_ingests_every_page_and_refresh_skips_unchanged(
    client: TestClient, world: World, site: str
) -> None:
    h = login(client, world.admin_email)
    res = client.post(
        f"/api/v1/kbs/{world.kb_id}/urls", json={"url": f"{site}/sitemap.xml", "mode": "sitemap"}, headers=h
    )
    assert res.status_code == 202, res.text
    results = res.json()
    assert len(results) == 2
    docs = {d["uri"]: d for d in client.get(f"/api/v1/kbs/{world.kb_id}/documents", headers=h).json()}
    billing = docs[f"{site}/help/billing"]
    assert billing["status"] == "READY" and billing["title"] == "Billing FAQ"
    assert "first day of each month" in chunks_of(billing["id"])[0].text
    before = {c.id for c in chunks_of(billing["id"])}

    again = client.post(
        f"/api/v1/kbs/{world.kb_id}/urls", json={"url": f"{site}/help/billing"}, headers=h
    ).json()
    assert again[0]["outcome"] == "replaced"
    assert {c.id for c in chunks_of(billing["id"])} == before, "unchanged page keeps its chunks"
    assert client.get(f"/api/v1/documents/{billing['id']}", headers=h).json()["status"] == "READY"


def test_missing_page_fails_visibly(client: TestClient, world: World, site: str) -> None:
    h = login(client, world.admin_email)
    [r] = client.post(f"/api/v1/kbs/{world.kb_id}/urls", json={"url": f"{site}/missing"}, headers=h).json()
    doc = client.get(f"/api/v1/documents/{r['document']['id']}", headers=h).json()
    assert doc["status"] == "FAILED" and "404" in doc["error"]


def test_private_addresses_are_blocked(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    for url in ("http://127.0.0.1:8000/", "http://169.254.169.254/latest/meta-data", "file:///etc/passwd"):
        res = client.post(f"/api/v1/kbs/{world.kb_id}/urls", json={"url": url}, headers=h)
        assert res.status_code == 422, url
        assert res.json()["error"]["code"] == "INVALID_URL"
