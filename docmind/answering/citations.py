"""Citation validator.

The model is told to end every sentence with markers like [1] that index the excerpts it
was given. This module enforces that contract on whatever came back:

- markers that don't point at a retrieved excerpt are removed;
- sentences left with no valid marker are dropped (an uncited claim is not shown);
- an explicit NO_ANSWER, or nothing cited at all, means the answer is refused.
"""

import re
from dataclasses import dataclass, field

from docmind.llm.prompts import NO_ANSWER
from docmind.llm.text import split_sentences

_MARKER = re.compile(r"\s*\[(\d{1,3})\]")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[\"'(*_]?[A-Z0-9])")
_TRAILING_MARKERS = re.compile(r"([.!?])((?:\s*\[\d{1,3}\])+)")


@dataclass
class Validation:
    text: str
    markers: list[int] = field(default_factory=list)  # valid markers, in order of first use
    removed_markers: list[int] = field(default_factory=list)
    dropped_sentences: list[str] = field(default_factory=list)
    sentence_count: int = 0
    cited_sentence_count: int = 0
    refused: bool = False

    @property
    def coverage(self) -> float:
        return self.cited_sentence_count / self.sentence_count if self.sentence_count else 0.0


def _split_line(line: str) -> list[str]:
    """Sentences of one line. Markers written after the full stop ("A. [1] B.") are moved
    before it first ("A [1]. B."), so every sentence carries its own markers."""
    line = _TRAILING_MARKERS.sub(lambda m: m.group(2) + m.group(1), line)
    return [p.strip() for p in _SENTENCE.split(line) if p.strip()]


def validate_citations(answer: str, n_context: int) -> Validation:
    raw = answer.strip()
    if not raw or NO_ANSWER in raw:
        return Validation(text="", refused=True)
    valid_order: list[int] = []
    removed: list[int] = []
    dropped: list[str] = []
    total = cited = 0
    out_lines: list[str] = []
    for line in raw.split("\n"):
        if not line.strip():
            continue
        kept: list[str] = []
        for sentence in _split_line(line):
            nums = [int(n) for n in re.findall(r"\[(\d{1,3})\]", sentence)]
            good = [n for n in nums if 1 <= n <= n_context]
            removed.extend(n for n in nums if not 1 <= n <= n_context)
            text_only = _MARKER.sub("", sentence).strip()
            if not text_only or re.fullmatch(r"[-*•\d.)\s]*", text_only):
                continue  # a bare marker or list bullet carries no claim
            total += 1
            if not good:
                dropped.append(text_only)
                continue
            cited += 1
            for n in good:
                if n not in valid_order:
                    valid_order.append(n)
            cleaned = re.sub(
                r"\[(\d{1,3})\]", lambda m: m.group(0) if 1 <= int(m.group(1)) <= n_context else "", sentence
            )
            kept.append(re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"[ \t]{2,}", " ", cleaned)).strip())
        if kept:
            out_lines.append(" ".join(kept))
    text = "\n".join(out_lines).strip()
    return Validation(
        text=text,
        markers=valid_order,
        removed_markers=removed,
        dropped_sentences=dropped,
        sentence_count=total,
        cited_sentence_count=cited,
        refused=not valid_order,
    )


def sentences_with_markers(text: str) -> list[tuple[str, list[int]]]:
    """(sentence without markers, its markers) — used by the faithfulness metric."""
    out: list[tuple[str, list[int]]] = []
    for line in text.split("\n"):
        for s in _split_line(line) if line.strip() else []:
            nums = [int(n) for n in re.findall(r"\[(\d{1,3})\]", s)]
            plain = _MARKER.sub("", s).strip()
            if plain:
                out.append((plain, nums))
    return out


__all__ = ["Validation", "sentences_with_markers", "split_sentences", "validate_citations"]
