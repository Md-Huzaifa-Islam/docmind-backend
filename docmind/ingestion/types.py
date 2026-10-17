from dataclasses import dataclass, field
from typing import Literal


@dataclass
class ParsedPage:
    page: int | None  # 1-based for PDFs, None for flowing documents
    text: str


@dataclass
class ParsedDocument:
    pages: list[ParsedPage]
    title: str | None = None
    # "markdown" when headings are written as `#` lines (MD, DOCX, HTML), "plain" otherwise.
    flavor: Literal["markdown", "plain", "pdf"] = "plain"


@dataclass
class Block:
    kind: Literal["heading", "para"]
    start: int
    end: int
    level: int = 0
    page: int | None = None


@dataclass
class CleanedDocument:
    text: str
    blocks: list[Block] = field(default_factory=list)


@dataclass
class ChunkSpec:
    ordinal: int
    text: str
    char_start: int
    char_end: int
    token_count: int
    page_number: int | None
    heading_path: str
