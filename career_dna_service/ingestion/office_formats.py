"""Office resume formats beyond .docx: Word 97-2003 (.doc) and OpenDocument (.odt).

Each reader returns the document's lines in reading order: header lines first,
then the body, then text the layout floats beside it - the same order the .docx
reader uses, so a format change does not reorder the resume the model reads.
"""

from __future__ import annotations

import io
import struct
import zipfile

_DOC_UNREADABLE = (
    "This Word file could not be read - it may be damaged or saved in a very "
    "old format. Open it in Word or Google Docs and save it as .docx or PDF, "
    "then upload."
)
_DOC_NOT_WORD = (
    "This file is not a Word document. Save your resume as .docx or PDF, "
    "then upload."
)
_DOC_ENCRYPTED = (
    "This Word file is password-protected. Remove the password (open it and "
    "save a copy as .docx or PDF), then upload again."
)
_ODT_UNREADABLE = (
    "This OpenDocument file could not be read - it may be damaged. Open it "
    "and save it again as .docx or PDF, then upload."
)

# -- Word 97-2003 binary (.doc) ----------------------------------------------------
#
# The text of a .doc lives in the WordDocument stream as "pieces": runs of
# 8-bit or UTF-16 characters whose order is given by the piece table (the Clx)
# in the table stream. The File Information Block at the start of WordDocument
# says which table stream to use, where the Clx is, and how many characters
# each story (main text, headers, text boxes) holds. [MS-DOC] 2.5 and 2.8.

_WORD_IDENT = 0xA5EC
_FIB_FLAGS_OFFSET = 0x0A
_FIB_WHICH_TABLE = 0x0200
_FIB_ENCRYPTED = 0x0100
_FIB_CLX_PAIR_INDEX = 33  # fcClx/lcbClx within FibRgFcLcb97
# Story lengths within FibRgLw97, in the order the stories follow each other.
_FIB_CCP_TEXT, _FIB_CCP_FTN, _FIB_CCP_HDD = 3, 4, 5
_FIB_CCP_MCR, _FIB_CCP_ATN, _FIB_CCP_EDN, _FIB_CCP_TXBX = 6, 7, 8, 9
_PIECE_COMPRESSED = 0x40000000
_FIELD_BEGIN, _FIELD_SEPARATOR, _FIELD_END = "\x13", "\x14", "\x15"
# Paragraph and cell marks end a line; anchors for pictures, footnote and
# comment references carry no text; an optional hyphen is invisible.
_DOC_CHARACTERS = str.maketrans({
    "\r": "\n",
    "\x0b": "\n",
    "\x0c": "\n",
    "\x07": "\n",
    "\x1e": "-",
    "\x1f": None,
    "\x01": None,
    "\x02": None,
    "\x03": None,
    "\x04": None,
    "\x05": None,
    "\x08": None,
})


def read_doc(data: bytes) -> str:
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
    except Exception as exc:  # olefile raises OSError, ValueError or struct errors
        raise ValueError(_DOC_UNREADABLE) from exc
    try:
        if not ole.exists("WordDocument"):
            raise ValueError(_DOC_NOT_WORD)
        word = ole.openstream("WordDocument").read()
        if len(word) < 0x200 or _u16(word, 0) != _WORD_IDENT:
            raise ValueError(_DOC_UNREADABLE)
        flags = _u16(word, _FIB_FLAGS_OFFSET)
        if flags & _FIB_ENCRYPTED:
            raise ValueError(_DOC_ENCRYPTED)
        table_name = "1Table" if flags & _FIB_WHICH_TABLE else "0Table"
        if not ole.exists(table_name):
            raise ValueError(_DOC_UNREADABLE)
        table = ole.openstream(table_name).read()
    finally:
        ole.close()

    try:
        lengths, clx_offset, clx_length = _fib_layout(word)
        text = _piece_text(word, table, clx_offset, clx_length)
    except (IndexError, struct.error) as exc:
        raise ValueError(_DOC_UNREADABLE) from exc

    stories: list[str] = []
    position = 0
    for length in lengths:
        stories.append(text[position:position + length])
        position += length
    main, _footnotes, headers, _macros, _comments, _endnotes, text_boxes = stories

    body = _doc_lines(main)
    known = set(body)
    header_lines = [line for line in _doc_lines(headers) if line not in known]
    known.update(header_lines)
    box_lines = [line for line in _doc_lines(text_boxes) if line not in known]
    lines = header_lines + body + box_lines
    if not lines:
        raise ValueError("This Word file appears to be empty or has no readable text.")
    return "\n".join(lines)


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _fib_layout(word: bytes) -> tuple[list[int], int, int]:
    """Story lengths, in story order, and where the piece table is."""
    csw = _u16(word, 32)
    rg_lw = 34 + csw * 2
    cslw = _u16(word, rg_lw)
    rg_lw += 2
    pairs = _u16(word, rg_lw + cslw * 4)
    rg_fc_lcb = rg_lw + cslw * 4 + 2
    if cslw <= _FIB_CCP_TXBX or pairs <= _FIB_CLX_PAIR_INDEX:
        raise IndexError("FIB too short for a Word 97 document")
    lengths = [
        max(struct.unpack_from("<i", word, rg_lw + field * 4)[0], 0)
        for field in (
            _FIB_CCP_TEXT, _FIB_CCP_FTN, _FIB_CCP_HDD, _FIB_CCP_MCR,
            _FIB_CCP_ATN, _FIB_CCP_EDN, _FIB_CCP_TXBX,
        )
    ]
    clx_offset = _u32(word, rg_fc_lcb + _FIB_CLX_PAIR_INDEX * 8)
    clx_length = _u32(word, rg_fc_lcb + _FIB_CLX_PAIR_INDEX * 8 + 4)
    return lengths, clx_offset, clx_length


def _piece_text(word: bytes, table: bytes, offset: int, length: int) -> str:
    """Concatenate the pieces the piece table lists, in character order."""
    end = offset + length
    if end > len(table):
        raise IndexError("piece table outside the table stream")
    position = offset
    while position < end:
        kind = table[position]
        if kind == 0x01:  # Prc: formatting, not text. Unsigned, so the walk
            # always moves forward even through a malformed length.
            position += 3 + _u16(table, position + 1)
        elif kind == 0x02:  # Pcdt: the piece table itself
            size = _u32(table, position + 1)
            plc = table[position + 5:position + 5 + size]
            break
        else:
            raise IndexError("unknown Clx entry")
    else:
        raise IndexError("no piece table")

    count = (len(plc) - 4) // 12
    if count < 1:
        raise IndexError("empty piece table")
    starts = [_u32(plc, 4 * index) for index in range(count + 1)]
    descriptors = 4 * (count + 1)
    pieces: list[str] = []
    for index in range(count):
        characters = starts[index + 1] - starts[index]
        if characters <= 0:
            continue
        fc = _u32(plc, descriptors + 8 * index + 2)
        if fc & _PIECE_COMPRESSED:
            first = (fc & ~_PIECE_COMPRESSED) // 2
            raw = word[first:first + characters]
            pieces.append(raw.decode("cp1252", errors="replace"))
        else:
            raw = word[fc:fc + characters * 2]
            pieces.append(raw.decode("utf-16-le", errors="replace"))
    return "".join(pieces)


def _doc_lines(story: str) -> list[str]:
    """A story's lines: field results kept, field instructions dropped."""
    kept: list[str] = []
    in_instruction: list[bool] = []
    for character in story:
        if character == _FIELD_BEGIN:
            in_instruction.append(True)
        elif character == _FIELD_SEPARATOR:
            if in_instruction:
                in_instruction[-1] = False
        elif character == _FIELD_END:
            if in_instruction:
                in_instruction.pop()
        elif not any(in_instruction):
            kept.append(character)
    text = "".join(kept).translate(_DOC_CHARACTERS)
    lines = (line.strip() for line in text.split("\n"))
    return [line for line in lines if line]


# -- OpenDocument text (.odt) ------------------------------------------------------

_ODF_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_ODF_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_ODF_STYLE = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"
_ODF_DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
# A 10 MB upload can hold a zip whose XML inflates to gigabytes.
_ODF_MAX_XML_BYTES = 32 * 1024 * 1024
# Bookkeeping, comments and notes: not the resume's own lines.
_ODF_SKIPPED = frozenset({
    (_ODF_OFFICE, "annotation"),
    (_ODF_TEXT, "note"),
    (_ODF_TEXT, "sequence-decls"),
    (_ODF_TEXT, "tracked-changes"),
    (_ODF_TEXT, "user-field-decls"),
    (_ODF_TEXT, "variable-decls"),
})


def read_odt(data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        content = _odf_part(archive, "content.xml")
        styles = _odf_part(archive, "styles.xml") if "styles.xml" in archive.namelist() else None
        body = _odf_xml(content).find(f"{{{_ODF_OFFICE}}}body/{{{_ODF_OFFICE}}}text")
        style_root = _odf_xml(styles) if styles else None
    except (zipfile.BadZipFile, KeyError, OSError, SyntaxError) as exc:
        raise ValueError(_ODT_UNREADABLE) from exc
    if body is None:
        raise ValueError(_ODT_UNREADABLE)

    lines: list[str] = []
    _odf_blocks(body, lines)
    known = set(lines)
    header: list[str] = []
    footer: list[str] = []
    if style_root is not None:
        for page in style_root.iter(f"{{{_ODF_STYLE}}}master-page"):
            for part in page:
                kind = _odf_name(part)[1]
                target = header if kind.startswith("header") else footer if kind.startswith("footer") else None
                if target is None:
                    continue
                part_lines: list[str] = []
                _odf_blocks(part, part_lines)
                for line in part_lines:
                    if line not in known:
                        known.add(line)
                        target.append(line)
    lines = header + lines + footer
    if not lines:
        raise ValueError("This document appears to be empty or has no readable text.")
    return "\n".join(lines)


def _odf_part(archive: zipfile.ZipFile, name: str) -> bytes:
    if archive.getinfo(name).file_size > _ODF_MAX_XML_BYTES:
        raise OSError(f"{name} is larger than a resume can be")
    return archive.read(name)


def _odf_xml(data: bytes):
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    try:
        return etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise SyntaxError(str(exc)) from exc


def _odf_name(element) -> tuple[str, str]:
    tag = element.tag if isinstance(element.tag, str) else ""
    if tag.startswith("{"):
        namespace, _, local = tag[1:].partition("}")
        return namespace, local
    return "", tag


def _odf_blocks(container, out: list[str]) -> None:
    """Paragraphs and headings in document order, descending into lists,
    sections, tables and text boxes."""
    for child in container:
        name = _odf_name(child)
        if not name[1] or name in _ODF_SKIPPED:
            continue
        if name in {(_ODF_TEXT, "p"), (_ODF_TEXT, "h")}:
            line = _odf_inline(child).strip()
            if line:
                out.append(line)
            # A text box anchored in this paragraph is read where it sits.
            for box in child.iter(f"{{{_ODF_DRAW}}}text-box"):
                _odf_blocks(box, out)
        else:
            _odf_blocks(child, out)


def _odf_inline(element) -> str:
    parts = [element.text or ""]
    for child in element:
        name = _odf_name(child)
        if name == (_ODF_TEXT, "s"):
            count = child.get(f"{{{_ODF_TEXT}}}c", "1")
            parts.append(" " * (int(count) if count.isdigit() else 1))
        elif name == (_ODF_TEXT, "tab"):
            parts.append("\t")
        elif name == (_ODF_TEXT, "line-break"):
            parts.append("\n")
        elif name[0] == _ODF_DRAW or name in _ODF_SKIPPED or not name[1]:
            pass  # frames are read as blocks; notes and comments are not text
        else:
            parts.append(_odf_inline(child))
        parts.append(child.tail or "")
    return "".join(parts)
