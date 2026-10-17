import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from docmind.eval import metrics
from docmind.eval.__main__ import main as cli_main
from docmind.eval.generate import heuristic_question
from tests.factories import World, login
from tests.test_chat import DOCS
from tests.test_ingestion import upload

# --- metric functions ---------------------------------------------------------------


def test_percentile_nearest_rank() -> None:
    xs = [float(x) for x in range(1, 101)]
    assert metrics.percentile(xs, 50) == 50 and metrics.percentile(xs, 95) == 95
    assert metrics.percentile([7.0], 95) == 7.0 and metrics.percentile([], 50) == 0.0


def test_correctness_heuristic_is_token_f1() -> None:
    assert metrics.correctness_heuristic("Refunds within 30 days [1].", "Refunds within 30 days") == 1.0
    assert metrics.correctness_heuristic("Paris is in France.", "Refunds within 30 days") == 0.0
    partial = metrics.correctness_heuristic("Refunds are possible [1].", "Refunds within 30 days of purchase")
    assert 0 < partial < 1


def test_faithfulness_heuristic_checks_each_sentence_against_its_citations() -> None:
    chunks = {
        1: "Customers can request a full refund within 30 days of purchase.",
        2: "Invoices are emailed monthly.",
    }
    assert metrics.faithfulness_heuristic("Customers can request a refund within 30 days [1].", chunks) == 1.0
    # second sentence cites a chunk that doesn't support it
    assert (
        metrics.faithfulness_heuristic(
            "Refund within 30 days [1]. Refunds take one hour by phone [2].", chunks
        )
        == 0.5
    )


def test_cost_estimate() -> None:
    assert metrics.cost_usd("claude-opus-5-5", 1_000_000, 100_000) == pytest.approx(4.0 + 2.0)
    assert metrics.cost_usd("extractive-v1", 10_000, 10_000) == 0.0


def test_heuristic_questions() -> None:
    assert heuristic_question("SSO > Setting up Okta", "sso.md") == "How do I set up okta?"
    assert (
        heuristic_question("Billing > Refund window", "x")
        == "What does the documentation say about refund window?"
    )
    assert heuristic_question("FAQ > Can I pause my plan?", "x") == "Can I pause my plan?"


# --- API + runs ---------------------------------------------------------------------

QUESTIONS = [
    (
        "How many days do I have to request a refund?",
        "Customers can request a full refund within 30 days of purchase.",
        "refunds.md",
    ),
    (
        "What happens to annual plans cancelled after 30 days?",
        "They receive a prorated account credit instead of a refund.",
        "refunds.md",
    ),
    ("Where do I create API keys?", "Create API keys under Settings, then API keys.", "api.md"),
    ("What is the API rate limit?", "The API allows 600 requests per minute per workspace.", "api.md"),
]
OUT_OF_SCOPE = ["What is the capital of France?", "Who won the 2018 football world cup?"]


@pytest.fixture
def evalkb(client: TestClient, world: World) -> tuple[World, dict[str, str], dict[str, str]]:
    h = login(client, world.admin_email)
    results = upload(client, h, world.kb_id, *[(n, t.encode()) for n, t in DOCS.items()])
    doc_ids = {r["filename"]: r["document"]["id"] for r in results}
    return world, h, doc_ids


def _make_set(
    client: TestClient, h: dict[str, str], world: World, doc_ids: dict[str, str], name: str = "default"
) -> str:
    set_id: str = client.post(f"/api/v1/kbs/{world.kb_id}/eval-sets", json={"name": name}, headers=h).json()[
        "id"
    ]
    for q, a, doc in QUESTIONS:
        body = {"question": q, "expectedAnswer": a, "expectedDocumentId": doc_ids[doc]}
        assert client.post(f"/api/v1/eval-sets/{set_id}/items", json=body, headers=h).status_code == 201
    for q in OUT_OF_SCOPE:
        client.post(f"/api/v1/eval-sets/{set_id}/items", json={"question": q, "answerable": False}, headers=h)
    return set_id


def test_run_computes_metrics_and_per_question_results(client: TestClient, evalkb: Any) -> None:
    world, h, doc_ids = evalkb
    set_id = _make_set(client, h, world, doc_ids)
    res = client.post(f"/api/v1/eval-sets/{set_id}/runs", json={}, headers=h)
    assert res.status_code == 202
    run = client.get(f"/api/v1/eval-runs/{res.json()['id']}", headers=h).json()
    assert run["status"] == "COMPLETED", run["error"]
    m = run["metrics"]
    assert (m["items"], m["answerable"], m["unanswerable"]) == (6, 4, 2)
    assert m["hitAtK"] == 1.0
    assert m["refusalAccuracy"] == 1.0 and m["falseRefusalRate"] == 0.0
    assert m["faithfulness"] == 1.0
    assert 0.5 <= m["correctness"] <= 1.0
    assert m["latencyP95Ms"] >= m["latencyP50Ms"] >= 0 and m["costUsd"] == 0.0
    assert run["config"]["topK"] == 6 and run["config"]["judge"] == "heuristic"
    assert len(run["results"]) == 6
    first = run["results"][0]
    assert first["hit"] is True and first["citations"] and "30 days" in first["answer"]
    oos = [r for r in run["results"] if not r["item"]["answerable"]]
    assert all(r["refusedCorrectly"] and r["hit"] is None for r in oos)


def test_compare_two_configurations(client: TestClient, evalkb: Any) -> None:
    world, h, doc_ids = evalkb
    set_id = _make_set(client, h, world, doc_ids)
    a = client.post(f"/api/v1/eval-sets/{set_id}/runs", json={"topK": 6}, headers=h).json()
    b = client.post(f"/api/v1/eval-sets/{set_id}/runs", json={"topK": 1, "hybrid": False}, headers=h).json()
    assert b["label"] == "top-k 1 · vector only"
    cmp = client.get("/api/v1/eval-runs/compare", params={"a": a["id"], "b": b["id"]}, headers=h).json()
    assert cmp["a"]["config"]["topK"] == 6 and cmp["b"]["config"]["hybrid"] is False
    assert set(cmp["delta"]) >= {"hitAtK", "correctness", "faithfulness", "refusalAccuracy", "latencyP50Ms"}
    assert cmp["delta"]["hitAtK"] <= 0
    assert len(cmp["items"]) == 6
    history = client.get(f"/api/v1/eval-sets/{set_id}/runs", headers=h).json()
    assert [r["id"] for r in history] == [b["id"], a["id"]]


def test_set_crud_csv_import_and_generation(client: TestClient, evalkb: Any) -> None:
    world, h, _doc_ids = evalkb
    set_id = client.post(f"/api/v1/kbs/{world.kb_id}/eval-sets", json={"name": "imported"}, headers=h).json()[
        "id"
    ]
    assert (
        client.post(f"/api/v1/kbs/{world.kb_id}/eval-sets", json={"name": "imported"}, headers=h).status_code
        == 409
    )

    csv_text = (
        "question,expected_answer,expected_source,answerable\n"
        "How long do refunds take?,Within 5 business days.,refunds.md,true\n"
        "What is our stock price?,,,false\n"
        ",missing question,,\n"
        "Unknown doc?,x,nope.pdf,true\n"
    )
    res = client.post(
        f"/api/v1/eval-sets/{set_id}/import", files={"file": ("set.csv", csv_text, "text/csv")}, headers=h
    )
    assert res.json() == {
        "imported": 2,
        "errors": [
            {"line": 4, "message": "question is missing"},
            {"line": 5, "message": "expected_source 'nope.pdf' matches no document"},
        ],
    }
    detail = client.get(f"/api/v1/eval-sets/{set_id}", headers=h).json()
    assert [i["answerable"] for i in detail["items"]] == [True, False]
    assert detail["items"][0]["expectedDocumentTitle"] == "refunds.md"

    gen = client.post(f"/api/v1/eval-sets/{set_id}/generate", json={"count": 30}, headers=h).json()
    assert gen["added"] >= 4
    assert all(i["question"].endswith("?") and i["expectedDocumentId"] for i in gen["items"])
    assert all("never available" not in i["expectedAnswer"] for i in gen["items"])  # injected text skipped

    item_id = detail["items"][0]["id"]
    res = client.patch(
        f"/api/v1/eval-items/{item_id}", json={"question": "How long do refunds take to arrive?"}, headers=h
    )
    assert res.json()["question"] == "How long do refunds take to arrive?"
    res = client.patch(
        f"/api/v1/eval-items/{item_id}", json={"expectedDocumentId": str(uuid.uuid4())}, headers=h
    )
    assert res.status_code == 422
    assert client.delete(f"/api/v1/eval-items/{item_id}", headers=h).status_code == 204
    sets = client.get(f"/api/v1/kbs/{world.kb_id}/eval-sets", headers=h).json()
    assert next(s for s in sets if s["id"] == set_id)["itemCount"] == 1 + gen["added"]


def test_evals_are_admin_only_and_org_scoped(client: TestClient, evalkb: Any) -> None:
    world, h, doc_ids = evalkb
    set_id = _make_set(client, h, world, doc_ids, "scoped")
    member = login(client, world.member_email)
    assert client.get(f"/api/v1/eval-sets/{set_id}", headers=member).status_code == 403
    other = login(client, world.other_admin_email)
    assert client.get(f"/api/v1/eval-sets/{set_id}", headers=other).status_code == 404
    assert client.post(f"/api/v1/eval-sets/{set_id}/runs", json={}, headers=other).status_code == 404
    empty = client.post(f"/api/v1/kbs/{world.kb_id}/eval-sets", json={"name": "empty"}, headers=h).json()[
        "id"
    ]
    assert client.post(f"/api/v1/eval-sets/{empty}/runs", json={}, headers=h).status_code == 422


def test_cli_writes_markdown_report(
    client: TestClient, evalkb: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world, h, doc_ids = evalkb
    _make_set(client, h, world, doc_ids, "cli-set")
    kb = client.get(f"/api/v1/kbs/{world.kb_id}", headers=h).json()
    out = tmp_path / "eval-report.md"
    assert cli_main(["run", "--kb", kb["slug"], "--set", "cli-set", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "hit@6" in printed and "100.0%" in printed
    report = out.read_text()
    assert report.startswith("# DocMind evaluation report")
    assert "| Retrieval hit@6 | **100.0%**" in report
    assert "| Refusal accuracy | **100.0%**" in report
    assert report.count("fallback ✓") == 2
    assert cli_main(["run", "--kb", "no-such-kb", "--set", "x"]) == 2
