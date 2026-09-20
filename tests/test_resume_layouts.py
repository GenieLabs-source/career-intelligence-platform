"""One-, two- and three-column resumes read in reading order, losing nothing.

PDF: every mainstream generator (Word, Chromium and HTML-to-PDF tools, LaTeX)
writes each column's text contiguously, and pypdf's plain extraction follows
that order - so multi-column PDFs read correctly today. These pin that. The
real-font Chromium cases run with the opt-in browser suite because rendering
them needs Playwright.

DOCX: python-docx's ``paragraphs``/``tables`` view is the body's direct
children, all paragraphs then all tables. A resume template is not built that
way: its sidebar is a floating text box (invisible to that view), its contact
line is in the header (also invisible), and a two-column layout made of a
multi-row table interleaves. Each of those is a fixture here.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml

from career_dna_service.ingestion.file_parser import (
    _extract_docx,
    _extract_pdf,
    extract_text_from_bytes,
)


ROOT = Path(__file__).resolve().parents[1]

SIDE = ["CONTACT", "vishwas@example.com", "Pune, India", "SKILLS", "Python", "Kubernetes", "AWS"]
MAIN = [
    "EXPERIENCE",
    "Principal Engineer | Applied AI Consulting | 2020 - Present",
    "Led the platform team and shipped the agent framework.",
    "Software Engineer | Hitachi Vantara | 2018 - 2020",
    "Built storage telemetry pipelines.",
]
EDU = ["EDUCATION", "B.E. Computer Science", "Pune University, 2011", "CERTIFICATIONS", "AWS Solutions Architect"]

_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_V = 'xmlns:v="urn:schemas-microsoft-com:vml"'
_MC = (
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
)


def _paras(lines):
    return "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in lines)


def _docx_bytes(document) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _lines(text: str) -> list[str]:
    return text.splitlines()


# -- DOCX layouts ---------------------------------------------------------------


def test_a_one_row_two_cell_table_reads_sidebar_then_main():
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "\n".join(SIDE)
    table.cell(0, 1).text = "\n".join(MAIN)

    assert _lines(_extract_docx(_docx_bytes(doc))) == ["Vishwas Talule", *SIDE, *MAIN]


def test_a_multi_row_two_column_layout_reads_down_each_column():
    """Every row's cells used to interleave: "Pune, India" landed between a
    job title and its bullet."""
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    rows = max(len(SIDE), len(MAIN))
    table = doc.add_table(rows=rows, cols=2)
    for index in range(rows):
        table.cell(index, 0).text = SIDE[index] if index < len(SIDE) else ""
        table.cell(index, 1).text = MAIN[index] if index < len(MAIN) else ""

    assert _lines(_extract_docx(_docx_bytes(doc))) == ["Vishwas Talule", *SIDE, *MAIN]


def test_a_short_celled_data_table_still_reads_across():
    """A skills matrix is data, not a page layout."""
    doc = Document()
    doc.add_paragraph("SKILLS")
    table = doc.add_table(rows=3, cols=3)
    matrix = [["Skill", "Years", "Level"], ["Python", "8", "Expert"], ["AWS", "5", "Advanced"]]
    for r, row in enumerate(matrix):
        for c, value in enumerate(row):
            table.cell(r, c).text = value

    assert _lines(_extract_docx(_docx_bytes(doc))) == [
        "SKILLS", "Skill", "Years", "Level", "Python", "8", "Expert", "AWS", "5", "Advanced",
    ]


def test_newspaper_section_columns_read_in_order():
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    for line in SIDE + MAIN:
        doc.add_paragraph(line)
    doc.sections[0]._sectPr.append(parse_xml(f'<w:cols {_W} w:num="2" w:space="720"/>'))

    assert _lines(_extract_docx(_docx_bytes(doc))) == ["Vishwas Talule", *SIDE, *MAIN]


def test_a_vml_text_box_sidebar_is_read_where_it_is_anchored():
    """The sidebar of a Word template is a floating text box. It was dropped
    entirely - contact details and skills gone, silently."""
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    for line in MAIN:
        doc.add_paragraph(line)
    box = parse_xml(
        f'<w:p {_W} {_V}><w:r><w:pict><v:shape style="position:absolute"><v:textbox>'
        f"<w:txbxContent>{_paras(SIDE)}</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>"
    )
    doc.element.body.insert(1, box)

    assert _lines(_extract_docx(_docx_bytes(doc))) == ["Vishwas Talule", *SIDE, *MAIN]


def test_a_drawingml_text_box_is_read_once_despite_its_fallback_copy():
    """Word 2010+ writes a box twice: mc:Choice (DrawingML) and mc:Fallback
    (VML) with the same text. Read both and the sidebar counts double."""
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    for line in MAIN:
        doc.add_paragraph(line)
    box = parse_xml(
        f"<w:p {_W} {_V} {_MC}><w:r><mc:AlternateContent>"
        f'<mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic><a:graphicData uri="x">'
        f"<wps:wsp><wps:txbx><w:txbxContent>{_paras(SIDE)}</w:txbxContent></wps:txbx></wps:wsp>"
        f"</a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>"
        f'<mc:Fallback><w:pict><v:shape style="position:absolute"><v:textbox>'
        f"<w:txbxContent>{_paras(SIDE)}</w:txbxContent></v:textbox></v:shape></w:pict></mc:Fallback>"
        f"</mc:AlternateContent></w:r></w:p>"
    )
    doc.element.body.insert(1, box)

    lines = _lines(_extract_docx(_docx_bytes(doc)))
    assert lines == ["Vishwas Talule", *SIDE, *MAIN]
    assert lines.count("vishwas@example.com") == 1


def test_a_contact_line_in_the_header_is_read_first():
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "vishwas@example.com | +91 96572 12323 | Pune"
    doc.add_paragraph("Vishwas Talule")
    for line in MAIN:
        doc.add_paragraph(line)

    lines = _lines(_extract_docx(_docx_bytes(doc)))
    assert lines[0] == "vishwas@example.com | +91 96572 12323 | Pune"
    assert lines[1:] == ["Vishwas Talule", *MAIN]


def test_a_header_repeating_the_body_is_not_read_twice():
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "Vishwas Talule"
    doc.add_paragraph("Vishwas Talule")
    doc.add_paragraph("Principal Engineer")

    assert _lines(_extract_docx(_docx_bytes(doc))) == ["Vishwas Talule", "Principal Engineer"]


def test_body_text_after_a_table_stays_after_it():
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "\n".join(SIDE)
    table.cell(0, 1).text = "\n".join(MAIN)
    doc.add_paragraph("References available on request.")

    assert _lines(_extract_docx(_docx_bytes(doc))) == [
        "Vishwas Talule", *SIDE, *MAIN, "References available on request.",
    ]


def test_a_content_control_is_read_in_place():
    """Template fields are content controls; python-docx's paragraphs view
    skips them."""
    doc = Document()
    doc.add_paragraph("Vishwas Talule")
    control = parse_xml(f"<w:sdt {_W}><w:sdtContent>{_paras(MAIN)}</w:sdtContent></w:sdt>")
    doc.element.body.insert(1, control)

    assert _lines(_extract_docx(_docx_bytes(doc))) == ["Vishwas Talule", *MAIN]


@pytest.mark.parametrize("name", sorted(p.name for p in (ROOT / "test-resumes").glob("*.docx")))
def test_the_sample_resumes_read_exactly_as_before(name):
    """Single-column documents must come out byte-identical to the old
    paragraphs-then-tables read."""
    data = (ROOT / "test-resumes" / name).read_bytes()
    doc = Document(io.BytesIO(data))
    old = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    text = para.text.strip()
                    if text and text not in old:
                        old.append(text)

    assert extract_text_from_bytes(data, "docx") == "\n".join(old)


# -- PDF columns ------------------------------------------------------------------


def _pdf_from_runs(runs) -> bytes:
    """A one-page PDF placing each (x, y, text) run in the given stream order.

    That order is what decides how a generator's multi-column page reads back:
    Word, Chromium and LaTeX emit a whole column at a time."""

    def esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    stream = "BT /F1 10 Tf " + " ".join(
        f"1 0 0 1 {x} {y} Tm ({esc(t)}) Tj" for x, y, t in runs
    ) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1"))
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out.getvalue()


def _column(lines, x, top=740, step=14):
    return [(x, top - index * step, line) for index, line in enumerate(lines)]


def test_a_two_column_pdf_reads_sidebar_then_main():
    data = _pdf_from_runs(_column(SIDE, 40) + _column(MAIN, 220))
    assert _lines(_extract_pdf(data)) == [*SIDE, *MAIN]


def test_a_three_column_pdf_reads_column_by_column():
    data = _pdf_from_runs(_column(SIDE, 40) + _column(EDU, 200) + _column(MAIN, 380))
    assert _lines(_extract_pdf(data)) == [*SIDE, *EDU, *MAIN]


def test_a_single_column_pdf_reads_top_to_bottom():
    lines = ["Vishwas Talule", "Principal Engineer", *MAIN]
    data = _pdf_from_runs(_column(lines, 40))
    assert _lines(_extract_pdf(data)) == lines


_CSS = (
    "body{font-family:Helvetica,Arial,sans-serif;font-size:11px;margin:36px}"
    "h1{font-size:20px;margin:0 0 4px}h3{margin:10px 0 2px;font-size:11px}p{margin:0 0 3px}"
    ".side{width:170px}.main{flex:1}.row{display:flex;gap:24px}"
)


def _html(lines):
    return "".join(f"<p>{line}</p>" for line in lines)


@pytest.mark.parametrize(
    ("label", "body", "expected"),
    [
        (
            "flex sidebar with banner and footer",
            f"<h1>Vishwas Talule</h1><div class=row><div class=side>{_html(SIDE)}</div>"
            f"<div class=main>{_html(MAIN)}</div></div><p>References available on request.</p>",
            ["Vishwas Talule", *SIDE, *MAIN, "References available on request."],
        ),
        (
            "css newspaper columns",
            f"<h1>Vishwas Talule</h1><div style='column-count:2;column-gap:28px'>{_html(SIDE + MAIN)}</div>",
            ["Vishwas Talule", *SIDE, *MAIN],
        ),
        (
            "three columns",
            f"<h1>Vishwas Talule</h1><div class=row><div class=side>{_html(SIDE)}</div>"
            f"<div class=side>{_html(EDU)}</div><div class=main>{_html(MAIN)}</div></div>",
            ["Vishwas Talule", *SIDE, *EDU, *MAIN],
        ),
    ],
)
def test_a_real_font_multi_column_pdf_reads_in_order(label, body, expected):
    """Chromium-rendered, proportional fonts: what an HTML-to-PDF resume
    builder actually emits."""
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to render PDF fixtures with Chromium")
    sync_api = pytest.importorskip("playwright.sync_api")

    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(f"<html><head><style>{_CSS}</style></head><body>{body}</body></html>")
        data = page.pdf(format="A4")
        browser.close()

    assert _lines(_extract_pdf(data)) == expected, label
