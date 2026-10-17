"""Runs an eval set through the real answering pipeline and stores per-item results and
aggregate metrics on the EvalRun."""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from docmind.answering.service import AnswerResult, answer_question
from docmind.core.kb_settings import KbSettings, dump_settings, load_settings
from docmind.db.models import Chunk, EvalItem, EvalResult, EvalRun, EvalSet, KnowledgeBase, RunStatus
from docmind.eval import metrics
from docmind.llm.embeddings import ProviderError, get_embedder
from docmind.llm.prompts import PROMPT_VERSION
from docmind.llm.providers import LlmProvider, Usage, get_llm

log = logging.getLogger("docmind.eval")

OVERRIDABLE = ("topK", "hybrid", "threshold")


def config_snapshot(kb: KnowledgeBase, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dump_settings(load_settings(kb.settings))
    merged = load_settings(
        {**base, **{k: v for k, v in (overrides or {}).items() if k in OVERRIDABLE and v is not None}}
    )
    llm, emb = get_llm(), get_embedder()
    return {
        "topK": merged.top_k,
        "hybrid": merged.hybrid,
        "threshold": merged.threshold,
        "llmProvider": llm.name,
        "llmModel": llm.model,
        "embeddingProvider": emb.name,
        "embeddingModel": emb.model,
        "promptVersion": PROMPT_VERSION,
        "judge": "heuristic" if llm.name == "mock" else "llm",
    }


def _consume(gen: Any) -> AnswerResult:
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            result: AnswerResult = stop.value
            return result


def aggregate(results: list[EvalResult], items: dict[uuid.UUID, EvalItem], model: str) -> dict[str, Any]:
    answerable = [r for r in results if items[r.item_id].answerable]
    unanswerable = [r for r in results if not items[r.item_id].answerable]
    with_source = [r for r in answerable if r.hit is not None]
    answered = [r for r in results if not r.refused and r.faithfulness is not None]
    latencies = [float(r.latency_ms) for r in results]
    tokens_in = sum(r.tokens_in for r in results)
    tokens_out = sum(r.tokens_out for r in results)

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "items": len(results),
        "answerable": len(answerable),
        "unanswerable": len(unanswerable),
        "hitAtK": mean([1.0 if r.hit else 0.0 for r in with_source]),
        "correctness": mean([r.correctness or 0.0 for r in answerable]),
        "faithfulness": mean([r.faithfulness or 0.0 for r in answered]),
        "refusalAccuracy": mean([1.0 if r.refused_correctly else 0.0 for r in unanswerable]),
        "falseRefusalRate": mean([1.0 if r.refused else 0.0 for r in answerable]),
        "latencyP50Ms": metrics.percentile(latencies, 50),
        "latencyP95Ms": metrics.percentile(latencies, 95),
        "tokensIn": tokens_in,
        "tokensOut": tokens_out,
        "costUsd": round(metrics.cost_usd(model, tokens_in, tokens_out), 6),
    }


def _score(
    llm: LlmProvider, item: EvalItem, result: AnswerResult, text_by_marker: dict[int, str], judge_usage: Usage
) -> tuple[float | None, float | None]:
    correctness: float | None = None
    faithfulness: float | None = None
    if llm.name == "mock":
        if item.answerable:
            correctness = (
                0.0 if result.refused else metrics.correctness_heuristic(result.answer, item.expected_answer)
            )
        if not result.refused:
            faithfulness = metrics.faithfulness_heuristic(result.answer, text_by_marker)
        return correctness, faithfulness
    try:
        if item.answerable:
            correctness = (
                0.0
                if result.refused
                else metrics.correctness_judge(
                    llm, item.question, item.expected_answer, result.answer, judge_usage
                )
            )
        if not result.refused:
            faithfulness = metrics.faithfulness_judge(llm, result.answer, text_by_marker, judge_usage)
    except (ProviderError, ValueError) as e:
        log.warning(
            "judge failed, using heuristics", extra={"extra_fields": {"item": str(item.id), "error": str(e)}}
        )
        if item.answerable and correctness is None:
            correctness = (
                0.0 if result.refused else metrics.correctness_heuristic(result.answer, item.expected_answer)
            )
        if not result.refused and faithfulness is None:
            faithfulness = metrics.faithfulness_heuristic(result.answer, text_by_marker)
    return correctness, faithfulness


def execute_run(db: Session, run_id: uuid.UUID) -> EvalRun:
    run = db.get(EvalRun, run_id)
    if run is None:
        raise ValueError(f"Eval run {run_id} not found")
    eval_set = db.get(EvalSet, run.set_id)
    assert eval_set is not None
    kb = db.get(KnowledgeBase, eval_set.kb_id)
    assert kb is not None
    run.status = RunStatus.RUNNING
    run.error = None
    db.execute(delete(EvalResult).where(EvalResult.run_id == run.id))
    db.commit()

    cfg = run.config_snapshot
    settings: KbSettings = load_settings(
        {
            **dump_settings(load_settings(kb.settings)),
            "topK": cfg["topK"],
            "hybrid": cfg["hybrid"],
            "threshold": cfg["threshold"],
        }
    )
    items = {
        i.id: i
        for i in db.scalars(select(EvalItem).where(EvalItem.set_id == eval_set.id).order_by(EvalItem.ordinal))
    }
    llm = get_llm()
    judge_usage = Usage()
    results: list[EvalResult] = []
    try:
        for item in items.values():
            result = _consume(answer_question(db, kb.id, settings, item.question, None, llm))
            db.commit()  # end the retrieval transaction (SET LOCAL) per question
            cited_ids = [c.chunk_id for c in result.citations]
            chunk_text = {
                str(c.id): c.text
                for c in db.scalars(select(Chunk).where(Chunk.id.in_([uuid.UUID(x) for x in cited_ids])))
            }
            text_by_marker = {c.marker: chunk_text.get(c.chunk_id, "") for c in result.citations}
            correctness, faithfulness = _score(llm, item, result, text_by_marker, judge_usage)
            retrieved_docs = [str(c.document_id) for c in result.retrieved]
            hit = None
            if item.answerable and item.expected_document_id is not None:
                hit = str(item.expected_document_id) in retrieved_docs
            r = EvalResult(
                run_id=run.id,
                item_id=item.id,
                retrieved_chunk_ids=[str(c.chunk_id) for c in result.retrieved],
                answer=result.answer,
                citations=[c.as_json() for c in result.citations],
                refused=result.refused,
                hit=hit,
                correctness=correctness,
                faithfulness=faithfulness,
                refused_correctly=(not item.answerable) and result.refused,
                latency_ms=result.latency_ms,
                tokens_in=result.usage.tokens_in,
                tokens_out=result.usage.tokens_out,
                debug={
                    "refusalReason": result.refusal_reason,
                    "bestSimilarity": result.best_similarity,
                    "confidence": result.confidence,
                    "confidenceLabel": result.confidence_label,
                    "chunks": result.debug.get("chunks", []),
                },
            )
            db.add(r)
            results.append(r)
        db.flush()
        run.metrics = aggregate(results, items, cfg.get("llmModel", ""))
        run.metrics["judgeTokens"] = judge_usage.tokens_in + judge_usage.tokens_out
        run.status = RunStatus.COMPLETED
    except Exception as e:
        db.rollback()
        run = db.get(EvalRun, run_id)
        assert run is not None
        run.status = RunStatus.FAILED
        run.error = str(e)[:1000]
        log.exception("eval run failed")
    run.finished_at = datetime.now(UTC)
    db.commit()
    return run


def create_run(
    db: Session, eval_set: EvalSet, overrides: dict[str, Any] | None = None, label: str = ""
) -> EvalRun:
    kb = db.get(KnowledgeBase, eval_set.kb_id)
    assert kb is not None
    cfg = config_snapshot(kb, overrides)
    if not label:
        label = f"top-k {cfg['topK']} · {'hybrid' if cfg['hybrid'] else 'vector only'}"
    run = EvalRun(set_id=eval_set.id, config_snapshot=cfg, label=label[:120], status=RunStatus.QUEUED)
    db.add(run)
    db.flush()
    return run
