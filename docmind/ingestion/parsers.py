"""File parsers. Each returns pages of raw text plus a flavor that tells the cleaner how
headings are expressed. DOCX and HTML are converted to markdown-style headings so all
structured formats share one cleaning path."""

import io
import os
from typing import Literal

import trafilatura
from docx import Document as DocxDocument
from pypdf import PdfReader

from docmind.ingestion.types import ParsedDocument, ParsedPage

Kind = Literal["pdf", "docx", "markdown", "text", "html"]

EXTENSIONS: dict[str, tuple[Kind, str]] = {
    ".pdf": ("pdf", "application/pdf"),
    ".docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".md": ("markdown", "text/markdown"),
    ".markdown": ("markdown", "text/markdown"),
    ".txt": ("text", "text/plain"),
}


class ParseError(Exception):
    pass


def detect(filename: str, head: bytes) -> tuple[Kind, str]:
    """Kind and MIME type from the extension, checked against the file's magic bytes."""
    ext = os.path.splitext(filename.lower())[1]
    if ext not in EXTENSIONS:
        raise ParseError(f"Unsupported file type '{ext or filename}'. Use PDF, DOCX, MD or TXT.")
    kind, mime = EXTENSIONS[ext]
    if kind == "pdf" and not head.startswith(b"%PDF"):
        raise ParseError("File has a .pdf extension but is not a PDF")
    if kind == "docx" and not head.startswith(b"PK"):
        raise ParseError("File has a .docx extension but is not a Word document")
    if kind in ("markdown", "text") and b"\x00" in head:
        raise ParseError("Text file contains binary data")
    return kind, mime


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def parse_pdf(data: bytes) -> ParsedDocument:
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [ParsedPage(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
    except Exception as e:  # pypdf raises many types on corrupt files
        raise ParseError(f"Could not read PDF: {e}") from e
    if not any(p.text.strip() for p in pages):
        raise ParseError("PDF has no extractable text (scanned images need OCR, which is not enabled)")
    title = (reader.metadata.title if reader.metadata else None) or None
    return ParsedDocument(pages=pages, title=title, flavor="pdf")


def parse_docx(data: bytes) -> ParsedDocument:
    try:
        doc = DocxDocument(io.BytesIO(data))
    except Exception as e:
        raise ParseError(f"Could not read DOCX: {e}") from e
    lines: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = (para.style.name if para.style is not None else "") or ""
        if style == "Title":
            lines.append(f"# {text}")
        elif style.startswith("Heading"):
            level = int(style.split()[-1]) if style.split()[-1].isdigit() else 2
            lines.append(f"{'#' * min(level + 1, 6)} {text}")
        elif style.startswith("List"):
            lines.append(f"- {text}")
            continue
        else:
            lines.append(text)
        lines.append("")
    for table in doc.tables:
        rows = [" | ".join(c.text.strip() for c in row.cells) for row in table.rows]
        lines.extend(["", *[f"| {r} |" for r in rows], ""])
    title = doc.core_properties.title or None
    return ParsedDocument(pages=[ParsedPage(None, "\n".join(lines))], title=title, flavor="markdown")


def parse_html(html: str, url: str | None = None) -> ParsedDocument:
    text = trafilatura.extract(
        html, url=url, output_format="markdown", include_tables=True, include_links=False, favor_recall=True
    )
    if not text or not text.strip():
        raise ParseError("No readable content found on the page")
    meta = trafilatura.extract_metadata(html, default_url=url)
    title = meta.title if meta is not None else None
    return ParsedDocument(pages=[ParsedPage(None, text)], title=title, flavor="markdown")


def parse_bytes(kind: Kind, data: bytes, url: str | None = None) -> ParsedDocument:
    if kind == "pdf":
        return parse_pdf(data)
    if kind == "docx":
        return parse_docx(data)
    if kind == "html":
        return parse_html(_decode(data), url)
    text = _decode(data)
    if not text.strip():
        raise ParseError("File is empty")
    return ParsedDocument(
        pages=[ParsedPage(None, text)], flavor="markdown" if kind == "markdown" else "plain"
    )


def guess_title(doc: ParsedDocument, fallback: str) -> str:
    if doc.title and doc.title.strip():
        return doc.title.strip()[:200]
    for page in doc.pages[:1]:
        for line in page.text.splitlines():
            s = line.strip().lstrip("#").strip()
            if s:
                return s[:200] if len(s) <= 120 else fallback
    return fallback
