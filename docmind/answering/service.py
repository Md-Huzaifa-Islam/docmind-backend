"""Grounded answering: rewrite → retrieve → gate → generate (streamed) → validate
citations → confidence. Used by the in-app chat, the public widget and the eval harness."""

import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from docmind.answering.citations import validate_citations
from docmind.answering.injection import looks_like_injection
from docmind.core.config import get_settings
from docmind.core.kb_settings import KbSettings
from docmind.ingestion.tokens import count_tokens, truncate_to_tokens
from docmind.llm.prompts import PROMPT_VERSION, ContextChunk
from docmind.llm.providers import LlmProvider, Usage, get_llm
from docmind.retrieval.search import Retrieved, retrieve


@dataclass
class Citation:
    marker: int
    chunk_id: str
    document_id: str
    document_title: str
    heading_path: str
    page_number: int | None

    def as_json(self) -> dict[str, Any]:
        return {
            "marker": self.marker,
            "chunkId": self.chunk_id,
            "documentId": self.document_id,
            "documentTitle": self.document_title,
            "headingPath": self.heading_path,
            "pageNumber": self.page_number,
        }


@dataclass
class AnswerResult:
    answer: str
    refused: bool
    refusal_reason: str | None
    citations: list[Citation]
    confidence: float
    confidence_label: str
    retrieved: list[Retrieved]
    best_similarity: float
    standalone_query: str
    latency_ms: int
    first_token_ms: int | None
    usage: Usage
    debug: dict[str, Any] = field(default_factory=dict)


def confidence_score(
    best_similarity: float, threshold: float, coverage: float, refused: bool
) -> tuple[float, str]:
    """0.6 × retrieval strength + 0.4 × citation coverage. Retrieval strength is the best
    similarity scaled so that twice the refusal threshold counts as fully confident."""
    if refused:
        return 0.0, "Low"
    strength = min(1.0, best_similarity / (2 * threshold)) if threshold > 0 else min(1.0, best_similarity)
    score = round(0.6 * strength + 0.4 * coverage, 3)
    label = "High" if score >= 0.7 else "Medium" if score >= 0.45 else "Low"
    return score, label


def build_context(chunks: list[Retrieved], budget_tokens: int) -> tuple[list[ContextChunk], list[str]]:
    """Excerpts in rank order until the token budget is spent (the first always fits,
    truncated if needed). Returns (context, ids of chunks left out)."""
    context: list[ContextChunk] = []
    skipped: list[str] = []
    used = 0
    for c in chunks:
        cost = count_tokens(c.text) + 30  # tag + attributes
        if context and used + cost > budget_tokens:
            skipped.append(str(c.chunk_id))
            continue
        text = c.text
        if not context and cost > budget_tokens:
            text = truncate_to_tokens(text, budget_tokens - 30)
        used += min(cost, budget_tokens)
        context.append(
            ContextChunk(
                marker=len(context) + 1,
                chunk_id=str(c.chunk_id),
                title=c.document_title,
                heading_path=c.heading_path,
                page_number=c.page_number,
                text=text,
            )
        )
    return context, skipped


def _stream_words(text: str) -> Generator[str]:
    for i, w in enumerate(text.split(" ")):
        yield w if i == 0 else " " + w


def answer_question(
    db: Session,
    kb_id: uuid.UUID,
    settings: KbSettings,
    question: str,
    history: list[tuple[str, str]] | None = None,
    llm: LlmProvider | None = None,
) -> Generator[dict[str, Any], None, AnswerResult]:
    """Yields `retrieval` and `delta` events and returns the final AnswerResult."""
    llm = llm or get_llm()
    usage = Usage()
    started = time.perf_counter()
    first_token: int | None = None

    standalone = question
    if history:
        standalone = llm.rewrite_query(history, question, usage).strip() or question

    retrieval = retrieve(db, kb_id, standalone, top_k=settings.top_k, hybrid=settings.hybrid)
    chunks = retrieval.chunks
    yield {
        "type": "retrieval",
        "query": standalone,
        "bestSimilarity": retrieval.best_similarity,
        "chunks": [{**c.debug(), "suspicious": looks_like_injection(c.text)} for c in chunks],
    }

    debug: dict[str, Any] = {
        "promptVersion": PROMPT_VERSION,
        "provider": getattr(llm, "name", "?"),
        "standaloneQuery": standalone,
        "threshold": settings.threshold,
        "topK": settings.top_k,
        "hybrid": settings.hybrid,
        "bestSimilarity": retrieval.best_similarity,
        "candidates": retrieval.candidates,
        "timingsMs": dict(retrieval.timings_ms),
        "chunks": [{**c.debug(), "suspicious": looks_like_injection(c.text)} for c in chunks],
    }

    def finish(
        answer: str, refused: bool, reason: str | None, citations: list[Citation], coverage: float
    ) -> AnswerResult:
        score, label = confidence_score(retrieval.best_similarity, settings.threshold, coverage, refused)
        debug["refusalReason"] = reason
        return AnswerResult(
            answer=answer,
            refused=refused,
            refusal_reason=reason,
            citations=citations,
            confidence=score,
            confidence_label=label,
            retrieved=chunks,
            best_similarity=retrieval.best_similarity,
            standalone_query=standalone,
            latency_ms=round((time.perf_counter() - started) * 1000),
            first_token_ms=first_token,
            usage=usage,
            debug=debug,
        )

    # Gate 1: nothing relevant enough was retrieved → don't ask the model to guess.
    if not chunks or retrieval.best_similarity < settings.threshold:
        first_token = round((time.perf_counter() - started) * 1000)
        for d in _stream_words(settings.fallback_text):
            yield {"type": "delta", "text": d}
        return finish(settings.fallback_text, True, "low_retrieval_score", [], 0.0)

    context, skipped = build_context(chunks, get_settings().max_context_tokens)
    debug["contextChunkIds"] = [c.chunk_id for c in context]
    debug["skippedForBudget"] = skipped

    t_gen = time.perf_counter()
    raw_parts: list[str] = []
    for delta in llm.stream_answer(standalone, context, usage):
        if first_token is None:
            first_token = round((time.perf_counter() - started) * 1000)
        raw_parts.append(delta)
        yield {"type": "delta", "text": delta}
    raw = "".join(raw_parts)
    debug["timingsMs"]["generate"] = round((time.perf_counter() - t_gen) * 1000, 1)
    debug["rawAnswer"] = raw

    # Gate 2: citations must point at retrieved excerpts, and something must be cited.
    v = validate_citations(raw, len(context))
    debug["validation"] = {
        "removedMarkers": v.removed_markers,
        "droppedSentences": v.dropped_sentences,
        "sentences": v.sentence_count,
        "citedSentences": v.cited_sentence_count,
        "coverage": round(v.coverage, 3),
    }
    if v.refused:
        reason = "model_declined" if "NO_ANSWER" in raw or not raw.strip() else "no_valid_citations"
        return finish(settings.fallback_text, True, reason, [], 0.0)

    by_marker = {c.marker: c for c in context}
    by_id = {str(c.chunk_id): c for c in chunks}
    citations = []
    for m in v.markers:
        ctx = by_marker[m]
        src = by_id[ctx.chunk_id]
        citations.append(
            Citation(
                marker=m,
                chunk_id=ctx.chunk_id,
                document_id=str(src.document_id),
                document_title=src.document_title,
                heading_path=src.heading_path,
                page_number=src.page_number,
            )
        )
    return finish(v.text, False, None, citations, v.coverage)
