from __future__ import annotations

"""
File parser for resume uploads — supports PDF and DOCX.
Returns clean plain text ready for Pipeline 1 (resume_pipeline.ingest_resume).
"""

import io
from typing import Literal

SUPPORTED_MIME = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword": "doc",
    "text/plain": "txt",
}

MAX_BYTES = 10 * 1024 * 1024  # 10 MB hard limit


def detect_format(filename: str, content_type: str) -> Literal["pdf", "docx", "txt"] | None:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext == "pdf" or content_type == "application/pdf":
        return "pdf"
    if ext in ("docx",) or "wordprocessingml" in content_type:
        return "docx"
    if ext in ("doc",) or content_type == "application/msword":
        return "doc"
    if ext == "txt" or content_type.startswith("text/plain"):
        return "txt"
    return None


def extract_text_from_bytes(data: bytes, fmt: Literal["pdf", "docx", "txt", "doc"]) -> str:
    if fmt == "pdf":
        return _extract_pdf(data)
    if fmt == "docx":
        return _extract_docx(data)
    if fmt == "txt":
        return data.decode("utf-8", errors="replace").strip()
    raise ValueError(f"Unsupported format: {fmt}. Upload PDF, DOCX, or TXT.")


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if text.strip():
            pages.append(text.strip())

    if not pages:
        raise ValueError(
            "PDF appears to be a scanned image with no selectable text. "
            "Please upload a text-based PDF or paste your resume as text."
        )

    return "\n\n".join(pages)


def _extract_docx(data: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(data))
    paragraphs: list[str] = []

    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            paragraphs.append(text)

    # Also extract from tables (many resume templates use tables for layout)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    text = para.text.strip()
                    if text and text not in paragraphs:
                        paragraphs.append(text)

    if not paragraphs:
        raise ValueError("DOCX file appears to be empty or has no readable text.")

    return "\n".join(paragraphs)
