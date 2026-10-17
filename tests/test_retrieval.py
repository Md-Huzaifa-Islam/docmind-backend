import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from docmind.db.models import Chunk
from docmind.db.session import session_scope
from docmind.retrieval.search import fts_query, retrieve, rrf_merge
from tests.factories import World, login
from tests.test_ingestion import upload

A, B, C, D = (uuid.UUID(int=i) for i in range(1, 5))


def test_rrf_merge_scores_and_order() -> None:
    merged = rrf_merge([[A, B, C], [C, A, D]], k=60)
    scores = dict(merged)
    assert scores[A] == pytest.approx(1 / 61 + 1 / 62)
    assert scores[C] == pytest.approx(1 / 63 + 1 / 61)
    assert scores[D] == pytest.approx(1 / 63)
    assert [i for i, _ in merged] == [A, C, B, D]


def test_rrf_ties_keep_first_seen_order() -> None:
    assert [i for i, _ in rrf_merge([[A], [B]])] == [A, B]
    assert [i for i, _ in rrf_merge([[B], [A]])] == [B, A]


def test_rrf_single_list_preserves_rank() -> None:
    assert [i for i, _ in rrf_merge([[C, A, B]])] == [C, A, B]


def test_fts_query_ors_content_words() -> None:
    assert fts_query("How do I rotate an API key?") == "rotate | api | key"
    assert fts_query("what is it?") is None
    assert fts_query("drop table'); --") == "drop | table"


DOCS = {
    "billing.md": "# Billing\n\n## Refund window\n\nCustomers can request a full refund within 30 days of purchase.\n\n"
    "## Invoices\n\nInvoices are emailed to the billing contact on the first day of every month.\n",
    "api.md": "# API\n\n## Authentication\n\nEvery request needs a bearer token created under Settings > API keys.\n\n"
    "## Rate limits\n\nThe API allows 600 requests per minute per workspace; error ERR-4291 means you hit it.\n",
    "sso.md": "# SSO\n\n## Okta\n\nTo connect Okta, create a SAML app and paste the metadata URL into Northwind.\n",
}


@pytest.fixture
def kb(client: TestClient, world: World) -> World:
    h = login(client, world.admin_email)
    results = upload(client, h, world.kb_id, *[(n, t.encode()) for n, t in DOCS.items()])
    assert all(r["outcome"] == "created" for r in results)
    # Same text in another org's KB must never leak into this KB's results.
    other = login(client, world.other_admin_email)
    upload(client, other, world.other_kb_id, ("billing.md", DOCS["billing.md"].encode()))
    return world


def test_hybrid_finds_relevant_chunk_first(kb: World) -> None:
    with session_scope() as db:
        res = retrieve(db, kb.kb_id, "How long do I have to get a refund?", top_k=3)
    top = res.chunks[0]
    assert top.heading_path == "Billing > Refund window"
    assert top.vector_rank is not None and top.fts_rank is not None
    assert res.best_similarity == max(c.similarity for c in res.chunks) > 0.1
    assert set(res.timings_ms) == {"embed", "vector", "fts", "merge"}


def test_full_text_rescues_exact_codes(kb: World) -> None:
    with session_scope() as db:
        hybrid = retrieve(db, kb.kb_id, "ERR-4291", top_k=1, hybrid=True)
    assert hybrid.chunks[0].heading_path == "API > Rate limits"
    assert hybrid.chunks[0].fts_rank == 1


def test_hybrid_off_uses_vectors_only(kb: World) -> None:
    with session_scope() as db:
        res = retrieve(db, kb.kb_id, "connect Okta SAML", top_k=2, hybrid=False)
    assert res.chunks[0].heading_path == "SSO > Okta"
    assert all(c.fts_rank is None for c in res.chunks)


def test_top_k_and_kb_isolation(kb: World) -> None:
    with session_scope() as db:
        res = retrieve(db, kb.kb_id, "refund invoices billing", top_k=20)
        other = retrieve(db, kb.other_kb_id, "rate limits API okta", top_k=20)
    assert len(res.chunks) == 5  # every chunk of this KB, nothing from the other org
    assert {c.document_title for c in other.chunks} == {"billing.md"}


def test_inactive_chunks_are_never_returned(kb: World) -> None:
    with session_scope() as db:
        db.execute(
            update(Chunk)
            .where(Chunk.kb_id == kb.kb_id, Chunk.heading_path == "SSO > Okta")
            .values(active=False)
        )
    with session_scope() as db:
        res = retrieve(db, kb.kb_id, "connect Okta SAML", top_k=10)
    assert all(c.heading_path != "SSO > Okta" for c in res.chunks)
