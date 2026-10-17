"""LLM providers behind one interface: OpenAI, Anthropic (Claude) and a deterministic,
offline Mock that answers extractively from the retrieved chunks."""

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, ClassVar, Protocol

import httpx

from docmind.answering.injection import looks_like_injection
from docmind.core.config import get_settings
from docmind.llm.embeddings import ProviderError
from docmind.llm.prompts import (
    ANSWER_SYSTEM,
    NO_ANSWER,
    REWRITE_SYSTEM,
    ContextChunk,
    build_answer_prompt,
    build_rewrite_prompt,
)
from docmind.llm.text import content_terms, split_sentences


@dataclass
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""


class LlmProvider(Protocol):
    name: str
    model: str

    def rewrite_query(self, history: list[tuple[str, str]], question: str, usage: Usage) -> str: ...

    def stream_answer(self, question: str, context: list[ContextChunk], usage: Usage) -> Iterator[str]: ...

    def complete(self, system: str, user: str, usage: Usage, max_tokens: int = 2000) -> str: ...


# --- Mock ------------------------------------------------------------------------


class MockLlmProvider:
    """Extractive answers: for each retrieved chunk, the sentence sharing the most
    (IDF-weighted) content terms with the question; the best one or two are returned in
    rank order, each cited. If the best sentence covers too little of the question, the
    answer is NO_ANSWER. Sentences that look like instructions to an AI are never used."""

    name = "mock"
    model = "extractive-v1"
    MIN_COVERAGE = 0.34  # share of the question's (IDF-weighted) terms the best sentence must contain
    MAX_SENTENCES = 2
    SECOND_SENTENCE_RATIO = 0.8  # another excerpt's sentence is added only if nearly as relevant

    def rewrite_query(self, history: list[tuple[str, str]], question: str, usage: Usage) -> str:
        usage.model = self.model
        return question

    def answer_text(self, question: str, context: list[ContextChunk]) -> str:
        q_terms = set(content_terms(question))
        if not q_terms or not context:
            return NO_ANSWER
        # IDF over the retrieved excerpts: a term found in every excerpt ("northwind") says
        # little about relevance; a term found nowhere (the thing being asked about) weighs most.
        docs = [set(content_terms(f"{c.heading_path} {c.text}")) for c in context]
        n = len(docs)
        weight = {t: math.log(1 + n / (sum(t in d for d in docs) + 0.5)) for t in q_terms}
        total = sum(weight.values())
        candidates: list[tuple[float, int, str]] = []
        for c in context:
            heading_terms = set(content_terms(c.heading_path))
            best: tuple[float, str] | None = None
            for sentence in split_sentences(c.text):
                if looks_like_injection(sentence) or len(sentence) < 12:
                    continue
                terms = set(content_terms(sentence))
                matched = q_terms & terms
                if not matched:
                    continue
                score = sum(weight[t] for t in matched) + 0.5 * sum(
                    weight[t] for t in (q_terms & heading_terms) - terms
                )
                if best is None or score > best[0]:
                    best = (score, sentence)
            if best is not None:
                candidates.append((best[0], c.marker, best[1]))
        if not candidates:
            return NO_ANSWER
        top = max(s for s, _, _ in candidates)
        if top / total < self.MIN_COVERAGE:
            return NO_ANSWER
        chosen = sorted(candidates, key=lambda x: (-x[0], x[1]))[: self.MAX_SENTENCES]
        chosen = [c for c in chosen if c[0] >= self.SECOND_SENTENCE_RATIO * top]
        chosen.sort(key=lambda x: x[1])
        parts = []
        for _, marker, sentence in chosen:
            s = sentence.strip().lstrip("-*• ").strip()
            end = s[-1] if s[-1] in ".!?" else "."
            parts.append(f"{s.rstrip('.!?')} [{marker}]{end}")
        return " ".join(parts)

    def stream_answer(self, question: str, context: list[ContextChunk], usage: Usage) -> Iterator[str]:
        text = self.answer_text(question, context)
        usage.model = self.model
        usage.tokens_in = sum(len(c.text.split()) for c in context) + len(question.split())
        usage.tokens_out = len(text.split())
        words = text.split(" ")
        for i, w in enumerate(words):
            yield w if i == 0 else " " + w

    def complete(self, system: str, user: str, usage: Usage, max_tokens: int = 2000) -> str:
        raise ProviderError("The mock provider has no free-form completion; callers use heuristics")


# --- OpenAI ----------------------------------------------------------------------


class OpenAILlmProvider:
    name = "openai"

    def __init__(self, api_key: str, model: str, base_url: str, max_tokens: int) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self._client = httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(60, connect=10),
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def _body(self, system: str, user: str, max_tokens: int, stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        return body

    def complete(self, system: str, user: str, usage: Usage, max_tokens: int = 2000) -> str:
        res = self._client.post("/chat/completions", json=self._body(system, user, max_tokens, False))
        if res.status_code >= 400:
            raise ProviderError(f"OpenAI chat failed: HTTP {res.status_code} {res.text[:200]}")
        data = res.json()
        usage.model = self.model
        usage.tokens_in += data.get("usage", {}).get("prompt_tokens", 0)
        usage.tokens_out += data.get("usage", {}).get("completion_tokens", 0)
        return str(data["choices"][0]["message"]["content"] or "").strip()

    def rewrite_query(self, history: list[tuple[str, str]], question: str, usage: Usage) -> str:
        return self.complete(REWRITE_SYSTEM, build_rewrite_prompt(history, question), usage, 200) or question

    def stream_answer(self, question: str, context: list[ContextChunk], usage: Usage) -> Iterator[str]:
        body = self._body(ANSWER_SYSTEM, build_answer_prompt(question, context), self.max_tokens, True)
        usage.model = self.model
        with self._client.stream("POST", "/chat/completions", json=body) as res:
            if res.status_code >= 400:
                res.read()
                raise ProviderError(f"OpenAI chat failed: HTTP {res.status_code} {res.text[:200]}")
            for line in res.iter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                event = json.loads(line[6:])
                if event.get("usage"):
                    usage.tokens_in = event["usage"].get("prompt_tokens", 0)
                    usage.tokens_out = event["usage"].get("completion_tokens", 0)
                for choice in event.get("choices", []):
                    delta = choice.get("delta", {}).get("content")
                    if delta:
                        yield delta


# --- Anthropic -------------------------------------------------------------------


class AnthropicLlmProvider:
    """Claude via the official SDK. Grounded Q&A is a short task, so effort is `low`
    (thinking can't be disabled on current models; low effort keeps time to first token
    down). Server-side refusal fallbacks are on so a classifier decline doesn't surface as
    an empty answer."""

    name = "anthropic"
    BETAS: ClassVar[list[str]] = ["server-side-fallback-2026-07-01"]

    def __init__(self, api_key: str, model: str, max_tokens: int) -> None:
        import anthropic

        self.model = model
        self.max_tokens = max_tokens
        self._client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=60.0)

    def _kwargs(self, system: str, user: str, max_tokens: int) -> dict[str, Any]:
        return {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {"effort": "low"},
            "betas": self.BETAS,
            "fallbacks": "default",
        }

    def complete(self, system: str, user: str, usage: Usage, max_tokens: int = 2000) -> str:
        import anthropic

        try:
            msg = self._client.beta.messages.create(**self._kwargs(system, user, max(max_tokens, 2000)))
        except anthropic.APIError as e:
            raise ProviderError(f"Anthropic request failed: {e}") from e
        usage.model = msg.model
        usage.tokens_in += msg.usage.input_tokens
        usage.tokens_out += msg.usage.output_tokens
        if msg.stop_reason == "refusal":
            return ""
        return "".join(b.text for b in msg.content if b.type == "text").strip()

    def rewrite_query(self, history: list[tuple[str, str]], question: str, usage: Usage) -> str:
        return self.complete(REWRITE_SYSTEM, build_rewrite_prompt(history, question), usage) or question

    def stream_answer(self, question: str, context: list[ContextChunk], usage: Usage) -> Iterator[str]:
        import anthropic

        kwargs = self._kwargs(ANSWER_SYSTEM, build_answer_prompt(question, context), self.max_tokens)
        try:
            with self._client.beta.messages.stream(**kwargs) as stream:
                yield from stream.text_stream
                final = stream.get_final_message()
        except anthropic.APIError as e:
            raise ProviderError(f"Anthropic request failed: {e}") from e
        usage.model = final.model
        usage.tokens_in = final.usage.input_tokens
        usage.tokens_out = final.usage.output_tokens
        if final.stop_reason == "refusal":
            yield f"\n{NO_ANSWER}"


@lru_cache
def get_llm() -> LlmProvider:
    s = get_settings()
    if s.llm_provider == "openai":
        if not s.openai_api_key:
            raise ProviderError("LLM_PROVIDER=openai requires OPENAI_API_KEY")
        return OpenAILlmProvider(
            s.openai_api_key, s.openai_chat_model, s.openai_base_url, s.max_answer_tokens
        )
    if s.llm_provider == "anthropic":
        if not s.anthropic_api_key:
            raise ProviderError("LLM_PROVIDER=anthropic requires ANTHROPIC_API_KEY")
        return AnthropicLlmProvider(s.anthropic_api_key, s.anthropic_model, s.max_answer_tokens)
    return MockLlmProvider()
