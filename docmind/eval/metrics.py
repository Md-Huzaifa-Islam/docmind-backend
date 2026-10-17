"""Eval metrics. Heuristic versions are deterministic (mock mode); the LLM-as-judge versions
are used when a real LLM provider is configured."""

import json
import math
import re

from docmind.answering.citations import sentences_with_markers
from docmind.llm.embeddings import ProviderError
from docmind.llm.providers import LlmProvider, Usage
from docmind.llm.text import content_terms, f1_overlap

# USD per 1M tokens (input, output). Estimates for the cost column; edit when prices change.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "text-embedding-3-small": (0.02, 0.0),
}

SUPPORTED_THRESHOLD = 0.6  # share of a sentence's content terms found in its cited chunks


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile (p in 0..100)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def cost_usd(model: str, tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return tokens_in / 1e6 * price_in + tokens_out / 1e6 * price_out


def correctness_heuristic(answer: str, expected: str) -> float:
    """Token-overlap F1 between the answer (markers removed) and the expected answer."""
    return round(f1_overlap(re.sub(r"\[\d+\]", "", answer), expected), 4)


def faithfulness_heuristic(answer: str, chunk_text_by_marker: dict[int, str]) -> float:
    """Share of answer sentences whose content terms are mostly present in the chunks that
    sentence cites."""
    sentences = sentences_with_markers(answer)
    if not sentences:
        return 0.0
    supported = 0
    for sentence, markers in sentences:
        terms = set(content_terms(sentence))
        source = set()
        for m in markers:
            source |= set(content_terms(chunk_text_by_marker.get(m, "")))
        if terms and len(terms & source) / len(terms) >= SUPPORTED_THRESHOLD:
            supported += 1
    return round(supported / len(sentences), 4)


JUDGE_CORRECTNESS = """You grade answers from a documentation assistant against a reference answer.
Score 1 if the answer contains the key facts of the reference and nothing contradicting it,
0.5 if it is partially correct or incomplete, 0 if it is wrong, missing or contradicts it.
Reply with JSON only: {"score": 0 | 0.5 | 1, "reason": "<one sentence>"}"""

JUDGE_FAITHFULNESS = """You check whether each numbered sentence of an answer is supported by the source excerpts it cites.
A sentence is supported only if every fact in it is stated in the excerpts.
Reply with JSON only: {"supported": [true|false for each sentence, in order]}"""


def _json(text: str) -> dict[str, object]:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ProviderError("Judge did not return JSON")
    data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ProviderError("Judge returned non-object JSON")
    return data


def correctness_judge(llm: LlmProvider, question: str, expected: str, answer: str, usage: Usage) -> float:
    user = f"Question: {question}\n\nReference answer: {expected}\n\nAnswer to grade: {answer}"
    data = _json(llm.complete(JUDGE_CORRECTNESS, user, usage, 300))
    score = float(str(data.get("score", 0)))
    return min((0.0, 0.5, 1.0), key=lambda s: abs(s - score))


def faithfulness_judge(
    llm: LlmProvider, answer: str, chunk_text_by_marker: dict[int, str], usage: Usage
) -> float:
    sentences = sentences_with_markers(answer)
    if not sentences:
        return 0.0
    excerpts = "\n\n".join(f"[{m}] {t}" for m, t in sorted(chunk_text_by_marker.items()))
    numbered = "\n".join(
        f"{i + 1}. {s} (cites {', '.join(map(str, ms)) or 'nothing'})" for i, (s, ms) in enumerate(sentences)
    )
    data = _json(
        llm.complete(JUDGE_FAITHFULNESS, f"Excerpts:\n{excerpts}\n\nSentences:\n{numbered}", usage, 500)
    )
    flags = data.get("supported")
    if not isinstance(flags, list) or not flags:
        raise ProviderError("Judge returned no verdicts")
    return round(sum(1 for f in flags[: len(sentences)] if f is True) / len(sentences), 4)
