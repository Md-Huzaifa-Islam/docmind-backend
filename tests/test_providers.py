"""Request shapes for the real providers, checked offline (no API keys in CI)."""

import json

import httpx
import pytest

from docmind.llm.embeddings import MockEmbeddingProvider, OpenAIEmbeddingProvider, ProviderError
from docmind.llm.prompts import ANSWER_SYSTEM, ContextChunk
from docmind.llm.providers import AnthropicLlmProvider, OpenAILlmProvider, Usage

CTX = [ContextChunk(1, "c1", "Refunds", "Billing > Refunds", None, "Refunds within 30 days.")]


def test_openai_chat_streams_deltas_and_usage() -> None:
    seen: dict[str, object] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.content)
        seen["auth"] = req.headers["authorization"]
        lines = [
            {"choices": [{"delta": {"content": "Refunds within 30 days"}}]},
            {"choices": [{"delta": {"content": " [1]."}}]},
            {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 9}},
        ]
        body = "".join(f"data: {json.dumps(x)}\n\n" for x in lines) + "data: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    p = OpenAILlmProvider("sk-test", "gpt-4.1-mini", "https://api.openai.com/v1", 500)
    p._client = httpx.Client(base_url="https://api.openai.com/v1", transport=httpx.MockTransport(handler))
    p._client.headers["Authorization"] = "Bearer sk-test"
    usage = Usage()
    out = "".join(p.stream_answer("How long for refunds?", CTX, usage))
    assert out == "Refunds within 30 days [1]."
    assert (usage.tokens_in, usage.tokens_out, usage.model) == (120, 9, "gpt-4.1-mini")
    body = seen["body"]
    assert isinstance(body, dict)
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
    assert body["messages"][0] == {"role": "system", "content": ANSWER_SYSTEM}
    assert '<document index="1"' in body["messages"][1]["content"]
    assert seen["auth"] == "Bearer sk-test"


def test_openai_embeddings_batch_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr("docmind.llm.embeddings.time.sleep", lambda _s: None)

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(len(body["input"]))
        if len(calls) == 1:
            return httpx.Response(429, json={"error": "slow down"})
        assert body["dimensions"] == 8 and body["model"] == "text-embedding-3-small"
        data = [{"index": i, "embedding": [float(i)] * 8} for i in reversed(range(len(body["input"])))]
        return httpx.Response(200, json={"data": data})

    p = OpenAIEmbeddingProvider("sk", "text-embedding-3-small", 8, "https://x", batch_size=2)
    p._client = httpx.Client(base_url="https://x", transport=httpx.MockTransport(handler))
    vecs = p.embed(["a", "b", "c"])
    assert calls == [2, 2, 1]  # first batch retried after 429
    assert [v[0] for v in vecs] == [0.0, 1.0, 0.0]  # sorted by index within each batch


def test_openai_errors_surface_as_provider_errors() -> None:
    p = OpenAILlmProvider("sk", "m", "https://x", 100)
    p._client = httpx.Client(
        base_url="https://x", transport=httpx.MockTransport(lambda r: httpx.Response(401, text="bad key"))
    )
    with pytest.raises(ProviderError, match="401"):
        list(p.stream_answer("q", CTX, Usage()))


def test_anthropic_request_uses_low_effort_and_server_side_fallbacks() -> None:
    p = AnthropicLlmProvider("sk-ant-test", "claude-opus-5-5", 4000)
    kw = p._kwargs(ANSWER_SYSTEM, "user text", 4000)
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"] == {"effort": "low"}
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["system"] == ANSWER_SYSTEM and kw["messages"] == [{"role": "user", "content": "user text"}]
    assert "temperature" not in kw and "thinking" not in kw


def test_mock_embeddings_are_deterministic_and_normalized() -> None:
    e = MockEmbeddingProvider(384)
    a, b = e.embed(["Refunds within 30 days", "Refunds within 30 days"])
    assert a == b and abs(sum(x * x for x in a) - 1) < 1e-9
    same = sum(x * y for x, y in zip(a, e.embed_one("refund window 30 days"), strict=True))
    other = sum(x * y for x, y in zip(a, e.embed_one("SAML metadata for Okta"), strict=True))
    assert same > 0.3 > other
