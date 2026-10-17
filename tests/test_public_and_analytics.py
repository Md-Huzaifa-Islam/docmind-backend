from typing import Any

import pytest
from fastapi.testclient import TestClient

from docmind.core.config import get_settings
from tests.factories import World, login
from tests.test_chat import DOCS, ask, parse_sse
from tests.test_ingestion import upload

ANON = "anon_test_12345"


@pytest.fixture
def kb(client: TestClient, world: World) -> tuple[World, dict[str, str]]:
    h = login(client, world.admin_email)
    upload(client, h, world.kb_id, *[(n, t.encode()) for n, t in DOCS.items()])
    return world, h


def widget_ask(
    client: TestClient, key: str, message: str, conversation_id: str | None = None, **headers: str
) -> Any:
    return client.post(
        f"/api/v1/public/{key}/chat",
        json={"anonId": ANON, "message": message, "conversationId": conversation_id},
        headers=headers,
    )


def test_widget_config_and_chat(client: TestClient, kb: tuple[World, dict[str, str]]) -> None:
    world, _ = kb
    cfg = client.get(f"/api/v1/public/{world.kb_public_key}/config").json()
    assert cfg["title"] == "Ask our docs" and cfg["color"].startswith("#") and len(cfg["starters"]) == 3

    res = widget_ask(client, world.kb_public_key, "How many days do I have to request a refund?")
    assert res.status_code == 200
    events = parse_sse(res.text)
    assert "retrieval" not in [e for e, _ in events], "no debug data on the public endpoint"
    msg = events[-1][1]["message"]
    assert "30 days" in msg["content"] and msg["citations"]
    assert "retrievalDebug" not in msg

    chunk = client.get(f"/api/v1/public/{world.kb_public_key}/chunks/{msg['citations'][0]['chunkId']}").json()
    assert chunk["fileUrl"] is None and "30 days" in chunk["text"]

    conv = events[0][1]["conversationId"]
    follow = widget_ask(client, world.kb_public_key, "What is the API rate limit?", conv)
    assert parse_sse(follow.text)[0][1]["conversationId"] == conv
    # Someone else's anon id can't continue the conversation or rate its answers.
    res = client.post(
        f"/api/v1/public/{world.kb_public_key}/chat",
        json={"anonId": "someone_else_99", "message": "hi", "conversationId": conv},
    )
    assert res.status_code == 404
    fb = client.post(
        f"/api/v1/public/{world.kb_public_key}/messages/{msg['id']}/feedback",
        json={"anonId": "someone_else_99", "rating": 1},
    )
    assert fb.status_code == 404
    fb = client.post(
        f"/api/v1/public/{world.kb_public_key}/messages/{msg['id']}/feedback",
        json={"anonId": ANON, "rating": 1},
    )
    assert fb.status_code == 200


def test_unknown_key_and_other_kb_chunks(client: TestClient, kb: tuple[World, dict[str, str]]) -> None:
    world, h = kb
    assert client.get("/api/v1/public/pk_nope/config").status_code == 404
    r = ask(client, h, world.kb_id, "How many days do I have to request a refund?")
    other_key = client.post(f"/api/v1/kbs/{world.kb_id}/rotate-key", headers=h).json()["publicKey"]
    assert client.get(f"/api/v1/public/{world.kb_public_key}/config").status_code == 404, "old key revoked"
    assert (
        client.get(f"/api/v1/public/{other_key}/chunks/{r['message']['citations'][0]['chunkId']}").status_code
        == 200
    )


def test_widget_rate_limit_per_ip(
    client: TestClient, kb: tuple[World, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _ = kb
    monkeypatch.setattr(get_settings(), "public_rate_limit_per_minute", 3)
    codes = [
        widget_ask(client, world.kb_public_key, "What is the API rate limit?").status_code for _ in range(4)
    ]
    assert codes == [200, 200, 200, 429]


def test_public_cors(
    client: TestClient, kb: tuple[World, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    world, h = kb
    url = f"/api/v1/public/{world.kb_public_key}/chat"
    pre = client.options(
        url, headers={"Origin": "https://shop.example", "Access-Control-Request-Method": "POST"}
    )
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == "https://shop.example"
    assert "access-control-allow-credentials" not in pre.headers
    res = client.get(
        f"/api/v1/public/{world.kb_public_key}/config", headers={"Origin": "https://shop.example"}
    )
    assert res.headers["access-control-allow-origin"] == "https://shop.example"
    # Private routes don't open up to that origin.
    res = client.get("/api/v1/kbs", headers={"Origin": "https://shop.example", **h})
    assert "access-control-allow-origin" not in res.headers

    monkeypatch.setattr(get_settings(), "widget_allowed_origins", ["https://docs.northwind.example"])
    pre = client.options(
        url, headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
    )
    assert pre.status_code == 403

    # Per-KB allowlist is enforced server-side too.
    client.patch(
        f"/api/v1/kbs/{world.kb_id}/settings",
        json={"allowedOrigins": ["https://docs.northwind.example"]},
        headers=h,
    )
    res = client.get(
        f"/api/v1/public/{world.kb_public_key}/config", headers={"Origin": "https://other.example"}
    )
    assert res.status_code == 403
    res = client.get(
        f"/api/v1/public/{world.kb_public_key}/config", headers={"Origin": "https://docs.northwind.example"}
    )
    assert res.status_code == 200


def test_analytics_numbers(client: TestClient, kb: tuple[World, dict[str, str]]) -> None:
    world, h = kb
    r1 = ask(client, h, world.kb_id, "How many days do I have to request a refund?")
    ask(client, h, world.kb_id, "What is the API rate limit?")
    ask(client, h, world.kb_id, "What is the capital of France?")
    ask(client, h, world.kb_id, "what is the capital of france?")
    widget_ask(client, world.kb_public_key, "Where do I create API keys?")
    client.post(
        f"/api/v1/messages/{r1['message']['id']}/feedback",
        json={"rating": -1, "comment": "wanted more detail"},
        headers=h,
    )

    a = client.get(f"/api/v1/kbs/{world.kb_id}/analytics", params={"days": 7}, headers=h).json()
    t = a["totals"]
    assert (t["questions"], t["refused"], t["answered"], t["conversations"]) == (5, 2, 3, 5)
    assert t["widgetShare"] == 0.2 and t["answerRate"] == 0.6
    assert (t["feedbackUp"], t["feedbackDown"], t["feedbackRatio"]) == (0, 1, 0.0)
    assert len(a["questionsPerDay"]) in (7, 8) and a["questionsPerDay"][-1]["questions"] == 5
    gap = a["contentGaps"][0]
    assert (
        gap["count"] == 2 and gap["refused"] and gap["question"].lower() == "what is the capital of france?"
    )
    titles = [d["title"] for d in a["topDocuments"]]
    assert set(titles) == {"refunds.md", "api.md"}
    assert a["recentNegativeFeedback"][0]["comment"] == "wanted more detail"
    assert a["recentNegativeFeedback"][0]["question"] == "How many days do I have to request a refund?"

    member = login(client, world.member_email)
    assert client.get(f"/api/v1/kbs/{world.kb_id}/analytics", headers=member).status_code == 403
