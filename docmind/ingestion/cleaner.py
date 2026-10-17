"""Turns parser output into clean text plus a list of structural blocks (headings and
paragraphs) with character offsets into that text. Chunk offsets later index into the
same string, which is what the source viewer highlights."""

import re
import unicodedata
from collections import Counter

from docmind.ingestion.types import Block, CleanedDocument, ParsedDocument

_ZERO_WIDTH = re.compile("[​‌‍⁠﻿­]")
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_LIST_OR_TABLE = re.compile(r"^\s*([-*+•]\s|\d+[.)]\s|\|)")
_PAGE_NUMBER = re.compile(r"^\s*(page\s*)?\d+(\s*(of|/)\s*\d+)?\s*$", re.IGNORECASE)
_SPACES = re.compile(r"[ \t\f\v]+")
_END_PUNCT = ".,;:!?)\"'-"


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ZERO_WIDTH.sub("", text)
    return text


def _inline(line: str) -> str:
    line = _MD_IMAGE.sub(r"\1", line)
    line = _MD_LINK.sub(r"\1", line)
    line = _HTML_TAG.sub("", line)
    return _SPACES.sub(" ", line).strip()


def looks_like_heading(line: str) -> bool:
    s = line.strip()
    if not s or len(s) > 70 or s[-1] in _END_PUNCT:
        return False
    words = s.split()
    if len(words) > 10 or _PAGE_NUMBER.match(s) or _LIST_OR_TABLE.match(s):
        return False
    first = s.lstrip("0123456789. ")
    return bool(first) and first[0].isupper()


class _Builder:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.blocks: list[Block] = []
        self.pos = 0

    def add(self, kind: str, text: str, level: int = 0, page: int | None = None) -> None:
        text = text.strip()
        if not text:
            return
        if self.parts:
            self.parts.append("\n\n")
            self.pos += 2
        start = self.pos
        self.parts.append(text)
        self.pos += len(text)
        self.blocks.append(
            Block(
                kind="heading" if kind == "heading" else "para",
                start=start,
                end=self.pos,
                level=level,
                page=page,
            )
        )

    def build(self) -> CleanedDocument:
        return CleanedDocument(text="".join(self.parts), blocks=self.blocks)


def _flush(b: _Builder, para: list[str], page: int | None) -> None:
    if para:
        b.add("para", _join_lines(para), page=page)
        para.clear()


def _join_lines(lines: list[str]) -> str:
    """Soft-wrapped prose lines become one line; list items and table rows keep their breaks."""
    out = ""
    for line in lines:
        if not out:
            out = line
        elif _LIST_OR_TABLE.match(line):
            out += "\n" + line
        elif out.endswith("-") and line[:1].islower() and len(out) > 1 and out[-2].isalpha():
            out = out[:-1] + line  # de-hyphenate "exam-\nple"
        else:
            out += " " + line
    return out


def _clean_markdown(doc: ParsedDocument, b: _Builder) -> None:
    for page in doc.pages:
        para: list[str] = []
        in_code = False
        code: list[str] = []

        for raw in normalize(page.text).split("\n"):
            if raw.strip().startswith("```"):
                if in_code:
                    b.add("para", "\n".join(code), page=page.page)
                    code.clear()
                    in_code = False
                else:
                    _flush(b, para, page.page)
                    in_code = True
                continue
            if in_code:
                code.append(raw.rstrip())
                continue
            m = _MD_HEADING.match(raw.strip())
            if m:
                _flush(b, para, page.page)
                b.add("heading", _inline(m.group(2)), level=len(m.group(1)), page=page.page)
                continue
            line = _inline(raw)
            if not line:
                _flush(b, para, page.page)
            else:
                para.append(line)
        if in_code and code:
            b.add("para", "\n".join(code), page=page.page)
        _flush(b, para, page.page)


def _clean_plain(doc: ParsedDocument, b: _Builder) -> None:
    for page in doc.pages:
        for para in re.split(r"\n\s*\n", normalize(page.text)):
            lines = [_inline(x) for x in para.split("\n")]
            lines = [x for x in lines if x]
            if not lines:
                continue
            if len(lines) == 1 and looks_like_heading(lines[0]):
                b.add("heading", lines[0], level=2, page=page.page)
            else:
                b.add("para", _join_lines(lines), page=page.page)


def _repeated_lines(pages: list[list[str]]) -> set[str]:
    """Header/footer lines: the same (digit-insensitive) line near the top or bottom of most pages."""
    if len(pages) < 3:
        return set()
    counts: Counter[str] = Counter()
    for lines in pages:
        edge = {re.sub(r"\d+", "#", x) for x in lines[:1] + lines[-1:]}
        counts.update(edge)
    return {k for k, v in counts.items() if v >= 0.6 * len(pages)}


def _clean_pdf(doc: ParsedDocument, b: _Builder) -> None:
    pages = [[_SPACES.sub(" ", x).strip() for x in normalize(p.text).split("\n")] for p in doc.pages]
    pages = [[x for x in lines if x] for lines in pages]
    repeated = _repeated_lines(pages)
    first_heading = True
    for page, lines in zip(doc.pages, pages, strict=True):
        if lines and re.sub(r"\d+", "#", lines[0]) in repeated:
            lines = lines[1:]
        if lines and re.sub(r"\d+", "#", lines[-1]) in repeated:
            lines = lines[:-1]
        lines = [x for x in lines if not _PAGE_NUMBER.match(x)]
        if not lines:
            continue
        width = max(len(x) for x in lines)
        para: list[str] = []

        for i, line in enumerate(lines):
            nxt = lines[i + 1] if i + 1 < len(lines) else None
            prev_ended = not para or (para[-1][-1:] in ".!?:" and len(para[-1]) < 0.85 * width)
            # A title directly followed by a section heading is two headings, not a paragraph.
            if prev_ended and looks_like_heading(line) and nxt is not None and not nxt[:1].islower():
                _flush(b, para, page.page)
                b.add("heading", line, level=1 if first_heading and page.page == 1 else 2, page=page.page)
                first_heading = False
                continue
            if para and (_LIST_OR_TABLE.match(line) is None) and prev_ended and para:
                _flush(b, para, page.page)
            para.append(line)
        _flush(b, para, page.page)


def clean(doc: ParsedDocument) -> CleanedDocument:
    b = _Builder()
    if doc.flavor == "markdown":
        _clean_markdown(doc, b)
    elif doc.flavor == "pdf":
        _clean_pdf(doc, b)
    else:
        _clean_plain(doc, b)
    return b.build()
