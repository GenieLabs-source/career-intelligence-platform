from __future__ import annotations

"""
File parser for resume uploads.

Returns clean plain text ready for Pipeline 1 (resume_pipeline.ingest_resume).
A file that holds a picture of a resume rather than its text - a scan, a photo -
raises NeedsTranscription, so the upload can have it read instead of refusing.
"""

import io
import unicodedata
import zipfile

from .office_formats import read_doc, read_odt
from .text_formats import read_html, read_rtf, read_txt

SUPPORTED_MIME = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword": "doc",
    "application/vnd.oasis.opendocument.text": "odt",
    "application/rtf": "rtf",
    "text/rtf": "rtf",
    "text/html": "html",
    "text/plain": "txt",
    "text/markdown": "txt",
    "image/jpeg": "jpeg",
    "image/png": "png",
    "image/webp": "webp",
}

MAX_BYTES = 10 * 1024 * 1024  # 10 MB hard limit

# What a person is told they may upload, in their words rather than MIME types.
ACCEPTED_FORMATS_LABEL = (
    "PDF, Word (.docx or .doc), OpenDocument (.odt), RTF, HTML, plain text, "
    "or a photo of your resume (JPG, PNG, WebP)"
)

_EXTENSIONS = {
    "pdf": "pdf",
    "docx": "docx",
    "doc": "doc",
    "odt": "odt",
    "rtf": "rtf",
    "htm": "html",
    "html": "html",
    "txt": "txt",
    "text": "txt",
    "md": "txt",
    "jpg": "jpeg",
    "jpeg": "jpeg",
    "png": "png",
    "webp": "webp",
}

# Formats a model reads by looking at them rather than from extracted text.
IMAGE_MEDIA_TYPES = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ODT_MIMETYPE = b"application/vnd.oasis.opendocument.text"

_PHOTO_MESSAGE = (
    "This is a photo or scan of a resume, and it could not be read. Export the "
    "original document as a PDF from Word or Google Docs, then upload."
)
_SCAN_MESSAGE = (
    "This PDF has no selectable text - it is a scan or a photo. Export "
    "the original document as a PDF from Word or Google Docs, then upload."
)


class NeedsTranscription(ValueError):
    """The file is a picture of a resume: its words are not stored as text.

    A ValueError, so a caller that cannot have the picture read refuses it with
    the same message it always did.
    """

    def __init__(self, message: str, *, media_type: str):
        super().__init__(message)
        self.media_type = media_type


def detect_format(filename: str, content_type: str, data: bytes | None = None) -> str | None:
    """The file's real format: its content first, then its name, then its MIME type.

    Names lie. A .doc renamed .docx, a PDF downloaded as "resume" with no
    extension, a Word file an HR portal labels application/octet-stream - each
    failed as "damaged" while being a perfectly good document of another kind.
    """
    sniffed = _sniff(data) if data else None
    if sniffed:
        return sniffed
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in _EXTENSIONS:
        return _EXTENSIONS[ext]
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in SUPPORTED_MIME:
        return SUPPORTED_MIME[media_type]
    if "wordprocessingml" in media_type:
        return "docx"
    return None


def _sniff(data: bytes) -> str | None:
    head = data[:1024]
    if b"%PDF-" in head:
        return "pdf"
    if head.startswith(_OLE_MAGIC):
        return "doc"
    if head.startswith(b"PK\x03\x04"):
        return _sniff_zip(data)
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if text.startswith(b"{\\rtf"):
        return "rtf"
    lowered = text[:64].lower()
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
        return "html"
    return None


def _sniff_zip(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            if "word/document.xml" in names:
                return "docx"
            if "content.xml" in names and "mimetype" in names:
                if archive.read("mimetype").strip() == _ODT_MIMETYPE:
                    return "odt"
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    return None


def extract_text_from_bytes(data: bytes, fmt: str) -> str:
    if fmt in IMAGE_MEDIA_TYPES:
        raise NeedsTranscription(_PHOTO_MESSAGE, media_type=IMAGE_MEDIA_TYPES[fmt])
    reader = _READERS.get(fmt)
    if reader is None:
        raise ValueError(f"Unsupported format: {fmt}. Upload {ACCEPTED_FORMATS_LABEL}.")
    return normalize_resume_text(reader(data))


# Characters a document carries that no reader of it ever sees: the soft
# hyphen a PDF keeps inside "devel-opment", zero-width spaces, word joiners and
# a stray byte-order mark. A model quoting the resume drops them, and the
# provenance check then could not find its quote in the text it was given.
_INVISIBLE = dict.fromkeys(map(ord, "­​⁠﻿"))
_KEPT_CONTROLS = frozenset("\t\n")


def normalize_resume_text(text: str) -> str:
    """The text a model and the provenance gate should both see.

    NFKC folds compatibility forms - the "ﬁ" ligature a PDF stores for "fi",
    full-width digits, an ellipsis character - into what a model writes when it
    copies them, so a verbatim quote of the resume is found in the resume.
    Unpaired surrogates (an emoji split by RTF, a broken PDF font map) become
    a replacement character: they cannot be encoded, and the upload's
    fingerprint is computed by encoding the text.
    """
    repaired = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    unified = repaired.replace("\r\n", "\n").replace("\r", "\n")
    folded = unicodedata.normalize("NFKC", unified).translate(_INVISIBLE)
    cleaned = "".join(
        character
        for character in folded
        if character in _KEPT_CONTROLS or unicodedata.category(character) != "Cc"
    )
    return cleaned.strip()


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
        raise NeedsTranscription(_SCAN_MESSAGE, media_type="application/pdf")

    return "\n\n".join(pages)


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"

# Inside a paragraph, the elements whose text a reader sees, mapped the way
# python-docx maps them: a line break is a newline, a page or column break is
# nothing.
_W_TEXT = f"{{{_W}}}t"
_W_TABS = frozenset({f"{{{_W}}}tab", f"{{{_W}}}ptab"})
_W_BREAK = f"{{{_W}}}br"
_W_CARRIAGE_RETURN = f"{{{_W}}}cr"
_W_NO_BREAK_HYPHEN = f"{{{_W}}}noBreakHyphen"
_W_SDT = f"{{{_W}}}sdt"
# Never paragraph text: properties, deleted or moved-away revisions, and text
# boxes (read as blocks where they are anchored) with their VML fallback copy.
_W_NOT_TEXT = frozenset({
    f"{{{_W}}}pPr",
    f"{{{_W}}}rPr",
    f"{{{_W}}}sdtPr",
    f"{{{_W}}}sdtEndPr",
    f"{{{_W}}}del",
    f"{{{_W}}}moveFrom",
    f"{{{_W}}}txbxContent",
    f"{{{_MC}}}Fallback",
})


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _showing_placeholder(sdt) -> bool:
    """An unfilled template field: its text is "Click here to enter text"."""
    properties = sdt.find(f"{{{_W}}}sdtPr")
    return properties is not None and properties.find(f"{{{_W}}}showingPlcHdr") is not None


def _paragraph_text(paragraph) -> str:
    """Every run's text, in order - including runs Word nests in containers.

    python-docx reads a paragraph's direct runs and hyperlinks only. Word puts
    runs inside more than that: a template's name and contact fields are inline
    content controls, an address can be a smart tag, an accepted edit is an
    insertion, a mailto link can be a simple field. Each of those vanished.
    """
    parts: list[str] = []

    def walk(node) -> None:
        for child in node.iterchildren():
            tag = child.tag
            if not isinstance(tag, str) or tag in _W_NOT_TEXT:
                continue
            if tag == _W_TEXT:
                parts.append(child.text or "")
            elif tag in _W_TABS:
                parts.append("\t")
            elif tag == _W_BREAK:
                kind = child.get(f"{{{_W}}}type")
                parts.append("\n" if kind in (None, "textWrapping") else "")
            elif tag == _W_CARRIAGE_RETURN:
                parts.append("\n")
            elif tag == _W_NO_BREAK_HYPHEN:
                parts.append("-")
            elif tag == _W_SDT and _showing_placeholder(child):
                continue
            else:
                walk(child)

    walk(paragraph)
    return "".join(parts)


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
            tag = _local(child.tag) if isinstance(child.tag, str) else ""
            if tag == "p":
                text = _paragraph_text(child).strip()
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
                if _showing_placeholder(child):
                    continue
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


_READERS = {
    "pdf": _extract_pdf,
    "docx": _extract_docx,
    "doc": read_doc,
    "odt": read_odt,
    "rtf": read_rtf,
    "html": read_html,
    "txt": read_txt,
}
