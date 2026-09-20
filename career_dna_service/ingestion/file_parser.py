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

    # Every failure here is the person's file, not the service, so it has to
    # come back as a ValueError the upload handler turns into a 422 that says
    # what to do. Left unguarded, a password-protected PDF from an HR portal,
    # a download cut short, or a .txt renamed .pdf raised pypdf's own types
    # and surfaced as "Internal Server Error - please try again", which every
    # retry repeated.
    #
    # Not a check on reader.is_encrypted: pypdf reports that for owner-password
    # PDFs too (print-restricted exports from LinkedIn and HR tools), and opens
    # them with the empty user password it already tries. Only a PDF that needs
    # a real password fails - on the page loop, as FileNotDecryptedError.
    from pypdf.errors import FileNotDecryptedError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages: list[str] = []
        for page in reader.pages:
            text = page.extract_text() or ""
            if text.strip():
                pages.append(text.strip())
    except FileNotDecryptedError as exc:
        raise ValueError(
            "This PDF is password-protected. Remove the password (open it "
            "and print or save it as a new PDF), then upload again."
        ) from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "This PDF could not be read - it may be damaged or not a real "
            "PDF. Export it again from your editor, then upload."
        ) from exc

    if not pages:
        raise ValueError(
            "This PDF has no selectable text - it is a scan or a photo. Export "
            "the original document as a PDF from Word or Google Docs, then upload."
        )

    return "\n\n".join(pages)


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _extract_docx(data: bytes) -> str:
    """Every line of the document, in the order a reader meets it.

    python-docx's ``paragraphs`` and ``tables`` are the body's direct children
    only, read as all paragraphs and then all tables. A resume template is not
    built that way. The sidebar of a current Word template is a floating text
    box, which that view does not see at all - contact details and skills
    vanished silently, and the quality gate could not notice because the text
    never existed. Contact lines in the page header were dropped the same way.
    A two-column layout made of a multi-row table came out with every row's
    cells interleaved, so "Pune, India" sat between a job title and its bullet.
    """
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    # A file that is not a real .docx (a renamed .doc, a truncated download)
    # is the person's to fix, and must say so rather than surface as a 500.
    try:
        doc = Document(io.BytesIO(data))
    except Exception as exc:
        raise ValueError(
            "This file could not be opened as a .docx. Open it in Word or "
            "Google Docs and save it again as .docx or PDF, then upload."
        ) from exc

    def in_fallback(node, stop) -> bool:
        parent = node.getparent()
        while parent is not None and parent is not stop:
            if parent.tag == f"{{{_MC}}}Fallback":
                return True
            parent = parent.getparent()
        return False

    def walk_blocks(container, out: list[str]) -> None:
        for child in container.iterchildren():
            tag = _local(child.tag)
            if tag == "p":
                text = Paragraph(child, doc).text.strip()
                if text:
                    out.append(text)
                # A floating text box anchored in this paragraph. Word writes
                # the box twice - a DrawingML mc:Choice and a VML mc:Fallback
                # carrying the same text - so the fallback copy is skipped or
                # the sidebar would be read twice.
                for box in child.iter(f"{{{_W}}}txbxContent"):
                    if not in_fallback(box, child):
                        walk_blocks(box, out)
            elif tag == "tbl":
                walk_table(child, out)
            elif tag == "sdt":
                content = child.find(f"{{{_W}}}sdtContent")
                if content is not None:
                    walk_blocks(content, out)

    def walk_table(tbl, out: list[str]) -> None:
        table = Table(tbl, doc)
        grid: list[list] = []
        seen: list = []
        for row in table.rows:
            cells = []
            for cell in row.cells:
                # A merged cell is reported once per grid column it spans.
                if any(cell._tc is tc for tc in seen):
                    cells.append(None)
                    continue
                seen.append(cell._tc)
                cells.append(cell)
            grid.append(cells)
        rendered: dict[int, list[str]] = {}
        for row in grid:
            for cell in row:
                if cell is not None:
                    lines: list[str] = []
                    walk_blocks(cell._tc, lines)
                    rendered[id(cell)] = lines
        filled = [lines for lines in rendered.values() if lines]
        columns = max((len(row) for row in grid), default=0)
        # A two- or three-column table holding running text anywhere is a page
        # layout - a sidebar beside a main column - and reads down each column.
        # A table of uniformly short cells (a skills matrix) is data and reads
        # across, keeping each row's values together.
        longest = max((len(" ".join(lines)) for lines in filled), default=0)
        multiline = sum(1 for lines in filled if len(lines) > 1)
        layout = 2 <= columns <= 3 and len(grid) >= 2 and (longest > 40 or multiline >= 1)
        order = (
            [row[index] for index in range(columns) for row in grid if index < len(row)]
            if layout
            else [cell for row in grid for cell in row]
        )
        for cell in order:
            if cell is not None:
                out.extend(rendered[id(cell)])

    body: list[str] = []
    walk_blocks(doc.element.body, body)

    def part_lines(part) -> list[str]:
        if part is None or part.is_linked_to_previous:
            return []
        lines: list[str] = []
        walk_blocks(part._element, lines)
        return lines

    # Headers and footers carry the contact line more often than not. Lines the
    # body already has (a name repeated in the header) are not read twice.
    known = set(body)
    header: list[str] = []
    footer: list[str] = []
    for section in doc.sections:
        parts = [section.header]
        if section.different_first_page_header_footer:
            parts.insert(0, section.first_page_header)
        for part in parts:
            for line in part_lines(part):
                if line not in known:
                    known.add(line)
                    header.append(line)
        for line in part_lines(section.footer):
            if line not in known:
                known.add(line)
                footer.append(line)

    paragraphs = header + body + footer
    if not paragraphs:
        raise ValueError("DOCX file appears to be empty or has no readable text.")

    return "\n".join(paragraphs)
