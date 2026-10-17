"""Embedding providers. The mock is deterministic and offline: hashed bag-of-words."""

import hashlib
import itertools
import math
import time
from collections import Counter
from functools import lru_cache
from typing import Protocol

import httpx

from docmind.core.config import get_settings
from docmind.llm.text import content_terms


class ProviderError(Exception):
    pass


class EmbeddingProvider(Protocol):
    name: str
    model: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class MockEmbeddingProvider:
    """Hashed bag-of-words: stemmed content terms (weight 1) and adjacent-term bigrams
    (weight 0.5) are hashed into `dim` buckets with a hash-derived sign, log-scaled and
    L2-normalized. Same text → same vector, on any machine."""

    name = "mock"
    model = "hashed-bow-v1"

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def _bucket(self, feature: str) -> tuple[int, float]:
        h = hashlib.blake2b(feature.encode(), digest_size=8).digest()
        n = int.from_bytes(h, "big")
        return n % self.dim, 1.0 if (n >> 40) & 1 else -1.0

    def embed_one(self, text: str) -> list[float]:
        terms = content_terms(text)
        weights: dict[str, float] = {t: 1.0 + math.log(n) for t, n in Counter(terms).items()}
        for (a, b), n in Counter(itertools.pairwise(terms)).items():
            weights[f"{a}_{b}"] = 0.5 * (1.0 + math.log(n))
        vec = [0.0] * self.dim
        for feat, w in weights.items():
            idx, sign = self._bucket(feat)
            vec[idx] += sign * w
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            vec[0] = 1.0  # empty text: a fixed unit vector keeps cosine defined
            return vec
        return [v / norm for v in vec]

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_one(t) for t in texts]


class OpenAIEmbeddingProvider:
    name = "openai"

    def __init__(self, api_key: str, model: str, dim: int, base_url: str, batch_size: int = 64) -> None:
        self.model = model
        self.dim = dim
        self.batch_size = batch_size
        self._client = httpx.Client(
            base_url=base_url, timeout=60, headers={"Authorization": f"Bearer {api_key}"}
        )

    def _post(self, batch: list[str]) -> list[list[float]]:
        body: dict[str, object] = {"model": self.model, "input": batch}
        if self.dim and "text-embedding-3" in self.model:
            body["dimensions"] = self.dim
        for attempt in range(4):
            res = self._client.post("/embeddings", json=body)
            if res.status_code == 429 or res.status_code >= 500:
                time.sleep(min(2**attempt, 8))
                continue
            if res.status_code >= 400:
                raise ProviderError(f"OpenAI embeddings failed: HTTP {res.status_code} {res.text[:200]}")
            data = sorted(res.json()["data"], key=lambda d: d["index"])
            return [d["embedding"] for d in data]
        raise ProviderError("OpenAI embeddings failed after retries")

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            out.extend(self._post(texts[i : i + self.batch_size]))
        return out


@lru_cache
def get_embedder() -> EmbeddingProvider:
    s = get_settings()
    if s.embedding_provider == "openai":
        if not s.openai_api_key:
            raise ProviderError("EMBEDDING_PROVIDER=openai requires OPENAI_API_KEY")
        return OpenAIEmbeddingProvider(
            s.openai_api_key,
            s.openai_embedding_model,
            s.embedding_dim,
            s.openai_base_url,
            s.embedding_batch_size,
        )
    return MockEmbeddingProvider(s.embedding_dim)


def embedding_input(heading_path: str, text: str) -> str:
    """What gets embedded for a chunk: its heading path gives short chunks their topic."""
    return f"{heading_path}\n{text}" if heading_path else text
