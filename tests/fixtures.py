"""Builders for real PDF and DOCX files (generated, so the tests need no binary fixtures)."""

import io

from docx import Document as DocxDocument
from fpdf import FPDF


def make_pdf(pages: list[tuple[str, list[str]]], title: str = "Test PDF") -> bytes:
    """Each page: (heading, paragraphs)."""
    pdf = FPDF()
    pdf.set_title(title)
    pdf.set_auto_page_break(auto=True, margin=15)
    for heading, paragraphs in pages:
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 16)
        pdf.multi_cell(0, 9, heading)
        pdf.ln(2)
        pdf.set_font("Helvetica", size=11)
        for para in paragraphs:
            pdf.multi_cell(0, 6, para)
            pdf.ln(3)
    return bytes(pdf.output())


def make_docx(title: str, sections: list[tuple[str, list[str]]]) -> bytes:
    doc = DocxDocument()
    doc.add_heading(title, level=0)
    for heading, paragraphs in sections:
        doc.add_heading(heading, level=1)
        for p in paragraphs:
            doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


REFUND_MD = """# Refund Policy

## Refund window

Customers can request a full refund within 30 days of purchase. Refunds are issued to the
original payment method within 5 business days.

## Exceptions

Annual plans cancelled after 30 days receive a prorated credit instead of a refund.
"""
