"""Resume formats that are text underneath: plain text, HTML, and RTF.

Each reader returns the document's lines in reading order. Normalisation shared
by every format (Unicode compatibility forms, invisible characters) happens once
in file_parser, not here.
"""

from __future__ import annotations

import codecs

# A text file arrives in whatever encoding the editor that saved it chose.
# Notepad's "Unicode" is UTF-16 with a byte-order mark; an older Windows editor
# writes cp1252. Decoding either as UTF-8 with replacement put a NUL between
# every letter, or a replacement character where every accent was, and the
# model was then asked to quote a resume that no longer said what it said.
_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    # UTF-32 before UTF-16: the UTF-32 LE mark begins with the UTF-16 LE one.
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def decode_text(data: bytes) -> str:
    """Decode a text file without losing its characters to the wrong codec."""
    for bom, codec in _BOMS:
        if data.startswith(bom):
            return data.decode(codec, errors="replace")
    utf16 = _bomless_utf16(data)
    if utf16 is not None:
        return data.decode(utf16, errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        # Not UTF-8, so a single-byte Windows encoding: every byte is a
        # character there, and cp1252 is what those editors write.
        return data.decode("cp1252", errors="replace")


def _bomless_utf16(data: bytes) -> str | None:
    """UTF-16 saved without a byte-order mark: ASCII text is every other byte."""
    sample = data[:4096]
    if len(sample) < 4:
        return None
    even_nuls = sample[0::2].count(0)
    odd_nuls = sample[1::2].count(0)
    half = len(sample) // 2
    if odd_nuls > half * 0.6 and even_nuls == 0:
        return "utf-16-le"
    if even_nuls > half * 0.6 and odd_nuls == 0:
        return "utf-16-be"
    return None


def read_txt(data: bytes) -> str:
    return decode_text(data)


# Elements that end a line when a browser renders them. Everything else is
# inline, and splitting there would break "<b>Senior</b> Engineer" in two.
_HTML_BLOCKS = (
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li",
    "main", "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
)
_HTML_INVISIBLE = ("head", "noscript", "script", "style", "svg", "template")


def read_html(data: bytes) -> str:
    """A resume saved as a web page, read as the text a browser would show."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(data, "lxml")
    for node in soup(_HTML_INVISIBLE):
        node.decompose()
    for line_break in soup.find_all("br"):
        line_break.replace_with("\n")
    for block in soup.find_all(_HTML_BLOCKS):
        block.insert_before("\n")
        block.insert_after("\n")
    # Whitespace inside HTML is layout, not content: collapse it per line.
    lines = (" ".join(line.split()) for line in soup.get_text().splitlines())
    return "\n".join(line for line in lines if line)


# RTF destinations whose content is never document text: font and colour
# tables, metadata, embedded pictures and objects, field instructions (the
# field's displayed result is kept), and bookmarks.
_RTF_SKIPPED_DESTINATIONS = frozenset({
    "annotation", "atnauthor", "atnid", "bkmkend", "bkmkstart", "colortbl",
    "colorschememapping", "datastore", "falt", "filetbl", "fldinst",
    "fonttbl", "generator", "info", "latentstyles", "listoverridetable",
    "listtable", "mmathPr", "object", "objdata", "pict", "revtbl", "rsidtbl",
    "stylesheet", "themedata", "xe", "xmlnstbl",
})
_RTF_NEWLINE_WORDS = frozenset({"line", "page", "par", "row", "sect"})
_RTF_TAB_WORDS = frozenset({"cell", "tab"})
_RTF_CHARACTER_WORDS = {
    "bullet": "•",
    "emdash": "—",
    "emspace": " ",
    "endash": "–",
    "enspace": " ",
    "ldblquote": "“",
    "lquote": "‘",
    "qmspace": " ",
    "rdblquote": "”",
    "rquote": "’",
}
_RTF_CODEPAGE_WORDS = {"ansi": "cp1252", "mac": "mac_roman", "pc": "cp437", "pca": "cp850"}


def read_rtf(data: bytes) -> str:
    """The text of an RTF document, decoded from its control words.

    RTF is a stream of groups, control words and literal characters. This
    walks it once with a small state machine: a group stack remembers whether
    the enclosing destination is skipped and how many fallback characters
    follow a Unicode escape.
    """
    source = data.decode("latin-1")
    if not source.lstrip().startswith("{\\rtf"):
        raise ValueError(
            "This file could not be read as RTF. Open it in Word or Google "
            "Docs and save it as .docx or PDF, then upload."
        )
    out: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip = False
    unicode_fallback = 1
    pending_fallback = 0
    codepage = "cp1252"
    length = len(source)
    index = 0

    def emit(text: str) -> None:
        nonlocal pending_fallback
        if pending_fallback:
            pending_fallback -= 1
        elif not skip:
            out.append(text)

    while index < length:
        char = source[index]
        if char == "{":
            stack.append((skip, unicode_fallback))
            index += 1
            continue
        if char == "}":
            skip, unicode_fallback = stack.pop() if stack else (False, 1)
            pending_fallback = 0
            index += 1
            continue
        if char in "\r\n":
            # Line breaks in the source are formatting of the file, not text.
            index += 1
            continue
        if char != "\\":
            emit(char)
            index += 1
            continue

        index += 1
        if index >= length:
            break
        symbol = source[index]
        if symbol in "\\{}":
            emit(symbol)
            index += 1
            continue
        if symbol == "'":
            hex_digits = source[index + 1:index + 3]
            index += 3
            try:
                emit(bytes([int(hex_digits, 16)]).decode(codepage, errors="replace"))
            except ValueError:
                pass
            continue
        if symbol == "*":
            # An ignorable destination: unknown to a reader that cannot use it.
            skip = True
            index += 1
            continue
        if symbol in "\r\n":
            emit("\n")
            index += 1
            continue
        if not symbol.isalpha():
            # Control symbols: a non-breaking space or hyphen is text; an
            # optional hyphen and the rest are not.
            if symbol == "~":
                emit(" ")
            elif symbol == "_":
                emit("-")
            index += 1
            continue

        start = index
        while index < length and source[index].isalpha():
            index += 1
        word = source[start:index]
        negative = index < length and source[index] == "-"
        digits_start = index + 1 if negative else index
        digits_end = digits_start
        while digits_end < length and source[digits_end].isdigit():
            digits_end += 1
        parameter: int | None = None
        if digits_end > digits_start:
            parameter = int(source[digits_start:digits_end])
            if negative:
                parameter = -parameter
            index = digits_end
        if index < length and source[index] == " ":
            index += 1  # the space that delimits a control word is not text

        if word == "bin" and parameter:
            index += max(parameter, 0)  # raw binary data follows
        elif word in _RTF_SKIPPED_DESTINATIONS:
            skip = True
        elif word == "u" and parameter is not None:
            emit(chr(parameter % 65536))
            pending_fallback = unicode_fallback
        elif word == "uc" and parameter is not None:
            unicode_fallback = max(parameter, 0)
        elif word == "ansicpg" and parameter:
            codepage = f"cp{parameter}"
            try:
                codecs.lookup(codepage)
            except LookupError:
                codepage = "cp1252"
        elif word in _RTF_CODEPAGE_WORDS:
            codepage = _RTF_CODEPAGE_WORDS[word]
        elif word in _RTF_NEWLINE_WORDS:
            emit("\n")
        elif word in _RTF_TAB_WORDS:
            emit("\t")
        elif word in _RTF_CHARACTER_WORDS:
            emit(_RTF_CHARACTER_WORDS[word])

    lines = (line.strip() for line in "".join(out).splitlines())
    return "\n".join(line for line in lines if line)
