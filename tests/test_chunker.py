import itertools

from docmind.ingestion.chunker import chunk_document
from docmind.ingestion.cleaner import clean
from docmind.ingestion.tokens import count_tokens
from docmind.ingestion.types import ParsedDocument, ParsedPage


def _md(text: str) -> ParsedDocument:
    return ParsedDocument(pages=[ParsedPage(None, text)], flavor="markdown")


def _sentences(prefix: str, n: int) -> str:
    return " ".join(f"{prefix} sentence number {i} explains one detail about the product." for i in range(n))


def test_cleaner_strips_markdown_syntax_and_keeps_offsets() -> None:
    doc = clean(
        _md("# Title\n\nSee [the docs](https://x.dev) for **more**.\nWrapped line.\n\n- one\n- two\n")
    )
    kinds = [(b.kind, doc.text[b.start : b.end]) for b in doc.blocks]
    assert kinds == [
        ("heading", "Title"),
        ("para", "See the docs for **more**. Wrapped line."),
        ("para", "- one\n- two"),
    ]


def test_chunks_never_cross_headings_and_carry_heading_path() -> None:
    text = (
        "# Billing\n\nIntro to billing.\n\n## Refunds\n\n"
        + _sentences("Refund", 3)
        + "\n\n## Invoices\n\n"
        + _sentences("Invoice", 2)
        + "\n\n# Security\n\nWe encrypt data."
    )
    doc = clean(_md(text))
    chunks = chunk_document(doc)
    paths = [c.heading_path for c in chunks]
    assert paths == ["Billing", "Billing > Refunds", "Billing > Invoices", "Security"]
    assert "Invoice" not in chunks[1].text and "Refund" not in chunks[2].text


def test_offsets_slice_the_cleaned_text_exactly() -> None:
    doc = clean(_md("# A\n\n" + _sentences("Alpha", 80) + "\n\n# B\n\n" + _sentences("Beta", 5)))
    chunks = chunk_document(doc, target_tokens=120, overlap_tokens=30)
    assert len(chunks) > 3
    for c in chunks:
        assert doc.text[c.char_start : c.char_end] == c.text
        assert c.token_count == count_tokens(c.text)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


def test_size_target_and_sentence_aligned_overlap() -> None:
    doc = clean(_md("# Long\n\n" + _sentences("Long", 120)))
    chunks = chunk_document(doc, target_tokens=200, overlap_tokens=40)
    assert len(chunks) >= 5
    for c in chunks:
        assert c.token_count <= 200
    for a, b in itertools.pairwise(chunks):
        assert b.char_start < a.char_end, "consecutive chunks should overlap"
        shared = doc.text[b.char_start : a.char_end]
        assert 0 < count_tokens(shared) <= 40
        assert shared.startswith("Long sentence number"), "overlap starts at a sentence boundary"


def test_default_sizes_target_500_with_80_overlap() -> None:
    doc = clean(_md("# Long\n\n" + _sentences("Long", 300)))
    chunks = chunk_document(doc)
    assert all(c.token_count <= 500 for c in chunks)
    assert max(c.token_count for c in chunks) > 400
    for a, b in itertools.pairwise(chunks):
        assert 0 < count_tokens(doc.text[b.char_start : a.char_end]) <= 80


def test_oversized_sentence_is_split_at_word_boundaries() -> None:
    giant = " ".join(["word"] * 1500) + "."
    doc = clean(_md("# Big\n\n" + giant))
    chunks = chunk_document(doc, target_tokens=500, overlap_tokens=80)
    assert len(chunks) >= 3
    assert all(c.token_count <= 500 for c in chunks)
    assert all(not c.text.startswith(" ") and not c.text.endswith(" ") for c in chunks)


def test_pdf_pages_are_chunk_boundaries_and_headers_removed() -> None:
    pages = [
        ParsedPage(
            i,
            f"Northwind Confidential\nSection {i} Title\n"
            f"Body text for page {i} that is a full sentence.\nPage {i} of 3",
        )
        for i in range(1, 4)
    ]
    doc = clean(ParsedDocument(pages=pages, flavor="pdf"))
    assert "Northwind Confidential" not in doc.text
    assert "of 3" not in doc.text
    chunks = chunk_document(doc)
    assert [c.page_number for c in chunks] == [1, 2, 3]
    assert chunks[1].heading_path.endswith("Section 2 Title")


def test_pdf_hyphenation_and_wrapped_lines_are_joined() -> None:
    page = ParsedPage(1, "Overview\nThe refund policy is exam-\nined every quarter by the finance\nteam.")
    doc = clean(ParsedDocument(pages=[page], flavor="pdf"))
    assert "examined every quarter by the finance team." in doc.text


def test_plain_text_headings_detected() -> None:
    doc = clean(ParsedDocument(pages=[ParsedPage(None, "Getting Started\n\nInstall the app. Then sign in.")]))
    assert [b.kind for b in doc.blocks] == ["heading", "para"]


def test_pdf_title_followed_by_section_heading_are_both_headings() -> None:
    page = ParsedPage(1, "Refund Policy\nRefund window\nCustomers can request a full refund within 30 days.")
    doc = clean(ParsedDocument(pages=[page], flavor="pdf"))
    assert [(b.kind, doc.text[b.start : b.end]) for b in doc.blocks] == [
        ("heading", "Refund Policy"),
        ("heading", "Refund window"),
        ("para", "Customers can request a full refund within 30 days."),
    ]
    assert chunk_document(doc)[0].heading_path == "Refund Policy > Refund window"
