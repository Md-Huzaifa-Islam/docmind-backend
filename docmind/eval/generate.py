"""Candidate Q&A generation from the knowledge base, for the admin to review and edit.

Mock mode uses a heuristic: walk documents round-robin, take a section's most informative
sentence as the expected answer and turn the section heading into a question. With a real
LLM each chunk is turned into a question/answer pair by the model."""

import json
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from docmind.answering.injection import looks_like_injection
from docmind.db.models import Chunk, Document
from docmind.llm.embeddings import ProviderError
from docmind.llm.providers import LlmProvider, Usage, get_llm
from docmind.llm.text import content_terms, split_sentences

GENERATE_SYSTEM = """Write one question a customer could ask that the documentation excerpt answers, and the answer in one or two sentences using only the excerpt.
Reply with JSON only: {"question": "...", "answer": "..."}"""


@dataclass
class Candidate:
    question: str
    expected_answer: str
    document_id: uuid.UUID


def _informative(sentence: str) -> float:
    words = len(sentence.split())
    if words < 6 or looks_like_injection(sentence):
        return -1
    return len(set(content_terms(sentence))) + (3 if re.search(r"\d", sentence) else 0)


def heuristic_question(heading_path: str, title: str) -> str:
    leaf = (heading_path.split(" > ")[-1] if heading_path else title).strip().rstrip(".:")
    if leaf.endswith("?"):
        return leaf
    low = leaf[0].lower() + leaf[1:] if leaf else leaf
    m = re.match(
        r"(?i)^(how to|setting up|configuring|enabling|connecting|creating|rotating|resetting)\s+(.*)", leaf
    )
    if m:
        verb = {
            "setting up": "set up",
            "configuring": "configure",
            "enabling": "enable",
            "connecting": "connect",
            "creating": "create",
            "rotating": "rotate",
            "resetting": "reset",
            "how to": "",
        }[m.group(1).lower()]
        rest = m.group(2)
        return f"How do I {verb + ' ' if verb else ''}{rest[0].lower() + rest[1:]}?"
    return f"What does the documentation say about {low}?"


def _llm_pair(llm: LlmProvider, chunk: Chunk) -> tuple[str, str] | None:
    try:
        text = llm.complete(GENERATE_SYSTEM, f"Section: {chunk.heading_path}\n\n{chunk.text}", Usage(), 400)
        m = re.search(r"\{.*\}", text, re.DOTALL)
        data = json.loads(m.group(0)) if m else {}
        q, a = str(data.get("question", "")).strip(), str(data.get("answer", "")).strip()
        return (q, a) if q.endswith("?") and a else None
    except (ProviderError, ValueError):
        return None


def generate_candidates(db: Session, kb_id: uuid.UUID, count: int = 30) -> list[Candidate]:
    rows = db.execute(
        select(Chunk, Document.title)
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.kb_id == kb_id, Chunk.active.is_(True))
        .order_by(Document.title, Chunk.ordinal)
    ).all()
    by_doc: dict[uuid.UUID, list[tuple[Chunk, str]]] = defaultdict(list)
    for chunk, title in rows:
        by_doc[chunk.document_id].append((chunk, title))
    queues = list(by_doc.values())
    llm = get_llm()
    out: list[Candidate] = []
    seen_questions: set[str] = set()
    idx = 0
    while len(out) < count and any(queues):
        queue = queues[idx % len(queues)]
        idx += 1
        if not queue:
            continue
        chunk, title = queue.pop(0)
        pair = _llm_pair(llm, chunk) if llm.name != "mock" else None
        if pair is None:
            best = max(split_sentences(chunk.text), key=_informative, default="")
            if _informative(best) < 0:
                continue
            pair = (heuristic_question(chunk.heading_path, title), best)
        if pair[0].lower() in seen_questions:
            continue
        seen_questions.add(pair[0].lower())
        out.append(Candidate(pair[0], pair[1], chunk.document_id))
    return out
