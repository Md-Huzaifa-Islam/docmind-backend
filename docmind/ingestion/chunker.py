"""Structure-aware chunking.

1. Blocks are grouped into sections: a section is the run of paragraphs under one heading
   path on one page. Chunks never cross a heading or a PDF page boundary.
2. Each section is split into units (sentences; list items and table rows are their own
   units; oversized sentences are cut at word boundaries).
3. Units are packed greedily up to the target size. The next chunk starts a few whole
   units back so consecutive chunks share up to `overlap` tokens of context.

Every chunk is a contiguous slice `text[char_start:char_end]` of the cleaned text.
"""

import re
from dataclasses import dataclass

from docmind.ingestion.tokens import count_tokens, token_boundaries
from docmind.ingestion.types import Block, ChunkSpec, CleanedDocument

_SENTENCE_END = re.compile(r"(?<=[.!?])[\"')\]]?\s+(?=[\"'(\[]?[A-Z0-9])|\n")
MAX_UNIT_TOKENS = 100


@dataclass
class _Unit:
    start: int
    end: int
    tokens: int


def _units(text: str, start: int, end: int) -> list[_Unit]:
    out: list[_Unit] = []
    pos = start
    segment = text[start:end]
    bounds = [m.end() for m in _SENTENCE_END.finditer(segment)]
    for b in [*bounds, len(segment)]:
        s, e = pos, start + b
        piece = text[s:e]
        lead = len(piece) - len(piece.lstrip())
        trail = len(piece) - len(piece.rstrip())
        s, e = s + lead, e - trail
        pos = start + b
        if e <= s:
            continue
        out.extend(_split_long(text, s, e))
    return out


def _split_long(text: str, start: int, end: int) -> list[_Unit]:
    tokens = count_tokens(text[start:end])
    if tokens <= MAX_UNIT_TOKENS:
        return [_Unit(start, end, tokens)]
    out: list[_Unit] = []
    piece_start = start
    used = 0
    last_end = start
    for s, e, cost in token_boundaries(text[start:end]):
        if used + cost > MAX_UNIT_TOKENS and used > 0:
            out.append(_Unit(piece_start, last_end, used))
            piece_start, used = start + s, 0
        used += cost
        last_end = start + e
    out.append(_Unit(piece_start, last_end, used))
    return out


def _sections(text: str, blocks: list[Block]) -> list[tuple[str, int | None, list[Block]]]:
    """(heading path, page, paragraphs) runs; a heading or a page change starts a new run."""
    sections: list[tuple[str, int | None, list[Block]]] = []
    stack: list[tuple[int, str]] = []
    current: list[Block] = []
    key: tuple[str, int | None] | None = None
    for blk in blocks:
        if blk.kind == "heading":
            while stack and stack[-1][0] >= blk.level:
                stack.pop()
            stack.append((blk.level, text[blk.start : blk.end]))
            continue
        k = (" > ".join(h for _, h in stack), blk.page)
        if key != k:
            if current and key is not None:
                sections.append((key[0], key[1], current))
            key, current = k, []
        current.append(blk)
    if current and key is not None:
        sections.append((key[0], key[1], current))
    return sections


def chunk_document(
    doc: CleanedDocument, target_tokens: int = 500, overlap_tokens: int = 80
) -> list[ChunkSpec]:
    text = doc.text
    chunks: list[ChunkSpec] = []
    for heading_path, page, paras in _sections(text, doc.blocks):
        units: list[_Unit] = []
        for p in paras:
            units.extend(_units(text, p.start, p.end))
        i, n = 0, len(units)
        while i < n:
            j, used = i, 0
            while j < n and (j == i or used + units[j].tokens <= target_tokens):
                used += units[j].tokens
                j += 1
            start, end = units[i].start, units[j - 1].end
            body = text[start:end]
            chunks.append(
                ChunkSpec(
                    ordinal=len(chunks),
                    text=body,
                    char_start=start,
                    char_end=end,
                    token_count=count_tokens(body),
                    page_number=page,
                    heading_path=heading_path,
                )
            )
            if j >= n:
                break
            k, shared = j, 0
            while k - 1 > i and shared + units[k - 1].tokens <= overlap_tokens:
                k -= 1
                shared += units[k].tokens
            i = k
    return chunks
