"""Hybrid retrieval: pgvector cosine top-N + Postgres full-text top-N, merged with
Reciprocal Rank Fusion, optionally reranked, cut to top-k."""

import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from docmind.db.models import Chunk, Document
from docmind.llm.embeddings import get_embedder
from docmind.llm.text import STOPWORDS, words

CANDIDATES = 20
RRF_K = 60


def rrf_merge(rankings: list[list[uuid.UUID]], k: int = RRF_K) -> list[tuple[uuid.UUID, float]]:
    """Reciprocal Rank Fusion: score(d) = Σ 1 / (k + rank_i(d)), ranks starting at 1.
    Ties keep the order in which ids were first seen (earlier lists win)."""
    scores: dict[uuid.UUID, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    order = {item: i for i, item in enumerate(dict.fromkeys(x for r in rankings for x in r))}
    return sorted(scores.items(), key=lambda kv: (-kv[1], order[kv[0]]))


@dataclass
class Retrieved:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    text: str
    heading_path: str
    page_number: int | None
    char_start: int
    char_end: int
    similarity: float
    vector_rank: int | None = None
    fts_rank: int | None = None
    fts_score: float | None = None
    rrf_score: float = 0.0

    def debug(self) -> dict[str, Any]:
        d = asdict(self)
        d["chunk_id"] = str(self.chunk_id)
        d["document_id"] = str(self.document_id)
        d["text"] = self.text[:300]
        return d


@dataclass
class RetrievalResult:
    chunks: list[Retrieved]
    best_similarity: float
    timings_ms: dict[str, float] = field(default_factory=dict)
    candidates: int = 0


class Reranker(Protocol):
    name: str

    def rerank(self, query: str, chunks: list[Retrieved]) -> list[Retrieved]: ...


class NoopReranker:
    """The optional rerank stage. A cross-encoder or Cohere/Voyage reranker plugs in here."""

    name = "none"

    def rerank(self, query: str, chunks: list[Retrieved]) -> list[Retrieved]:
        return chunks


_SAFE = re.compile(r"^[a-z0-9]+$")


def fts_query(question: str) -> str | None:
    """OR of the question's content words, so partial matches still rank (plainto/websearch
    would AND every word and miss most natural-language questions)."""
    terms = [
        w for w in dict.fromkeys(words(question)) if w not in STOPWORDS and _SAFE.match(w) and len(w) > 1
    ]
    return " | ".join(terms) if terms else None


def retrieve(
    db: Session,
    kb_id: uuid.UUID,
    query: str,
    top_k: int = 6,
    hybrid: bool = True,
    reranker: Reranker | None = None,
) -> RetrievalResult:
    t0 = time.perf_counter()
    qvec = get_embedder().embed([query])[0]
    t_embed = time.perf_counter()

    # Filtered HNSW: keep scanning the graph until enough rows pass the kb filter.
    db.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
    db.execute(text("SET LOCAL hnsw.ef_search = 100"))
    distance = Chunk.embedding.cosine_distance(qvec)
    base = (Chunk.kb_id == kb_id, Chunk.active.is_(True))
    vector_rows = db.execute(
        select(Chunk.id, (1 - distance).label("sim")).where(*base).order_by(distance).limit(CANDIDATES)
    ).all()
    vector_ids = [r.id for r in vector_rows]
    sims: dict[uuid.UUID, float] = {r.id: float(r.sim) for r in vector_rows}
    t_vector = time.perf_counter()

    fts_ids: list[uuid.UUID] = []
    fts_scores: dict[uuid.UUID, float] = {}
    q = fts_query(query) if hybrid else None
    if q:
        tsq = func.to_tsquery("english", q)
        rank = func.ts_rank_cd(Chunk.tsv, tsq)
        rows = db.execute(
            select(Chunk.id, rank.label("rank"), (1 - distance).label("sim"))
            .where(*base, Chunk.tsv.op("@@")(tsq))
            .order_by(rank.desc(), Chunk.id)
            .limit(CANDIDATES)
        ).all()
        fts_ids = [r.id for r in rows]
        for r in rows:
            fts_scores[r.id] = float(r.rank)
            sims[r.id] = float(r.sim)
    t_fts = time.perf_counter()

    merged = (
        rrf_merge([vector_ids, fts_ids])
        if hybrid
        else [(i, 1.0 / (RRF_K + n)) for n, i in enumerate(vector_ids, 1)]
    )
    ids = [i for i, _ in merged]
    rows_by_id = {
        c.id: (c, title)
        for c, title in db.execute(
            select(Chunk, Document.title)
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.id.in_(ids))
        ).all()
    }
    candidates: list[Retrieved] = []
    for cid, score in merged:
        if cid not in rows_by_id:
            continue
        c, title = rows_by_id[cid]
        candidates.append(
            Retrieved(
                chunk_id=c.id,
                document_id=c.document_id,
                document_title=title,
                text=c.text,
                heading_path=c.heading_path,
                page_number=c.page_number,
                char_start=c.char_start,
                char_end=c.char_end,
                similarity=round(sims.get(cid, 0.0), 4),
                vector_rank=vector_ids.index(cid) + 1 if cid in vector_ids else None,
                fts_rank=fts_ids.index(cid) + 1 if cid in fts_ids else None,
                fts_score=round(fts_scores[cid], 4) if cid in fts_scores else None,
                rrf_score=round(score, 5),
            )
        )
    ranked = (reranker or NoopReranker()).rerank(query, candidates)[:top_k]
    t_end = time.perf_counter()
    return RetrievalResult(
        chunks=ranked,
        best_similarity=max((c.similarity for c in ranked), default=0.0),
        candidates=len(candidates),
        timings_ms={
            "embed": round((t_embed - t0) * 1000, 1),
            "vector": round((t_vector - t_embed) * 1000, 1),
            "fts": round((t_fts - t_vector) * 1000, 1),
            "merge": round((t_end - t_fts) * 1000, 1),
        },
    )
