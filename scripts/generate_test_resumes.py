from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.shared import Inches, Pt, RGBColor


ROOT = Path(__file__).resolve().parents[1]
RESUME_DIR = ROOT / "test-resumes"
ACCENT = RGBColor(0x2E, 0x74, 0xB5)


def _configure_document(document: Document) -> None:
    section = document.sections[0]
    section.page_width = Inches(8.5)
    section.page_height = Inches(11)
    section.top_margin = Inches(0.7)
    section.bottom_margin = Inches(0.7)
    section.left_margin = Inches(0.8)
    section.right_margin = Inches(0.8)

    normal = document.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10)
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.line_spacing = 1.15

    for style_name, size, before, after in (
        ("Heading 1", 13, 12, 5),
        ("Heading 2", 11, 9, 4),
    ):
        style = document.styles[style_name]
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.color.rgb = ACCENT
        style.paragraph_format.space_before = Pt(before)
        style.paragraph_format.space_after = Pt(after)
        style.paragraph_format.keep_with_next = True

    bullet = document.styles["List Bullet"]
    bullet.font.name = "Calibri"
    bullet.font.size = Pt(10)
    bullet.paragraph_format.left_indent = Inches(0.375)
    bullet.paragraph_format.first_line_indent = Inches(-0.188)
    bullet.paragraph_format.space_after = Pt(3)
    bullet.paragraph_format.line_spacing = 1.15

    if "Resume Role" not in document.styles:
        role = document.styles.add_style("Resume Role", WD_STYLE_TYPE.PARAGRAPH)
    else:
        role = document.styles["Resume Role"]
    role.font.name = "Calibri"
    role.font.size = Pt(10)
    role.font.bold = True
    role.paragraph_format.space_before = Pt(5)
    role.paragraph_format.space_after = Pt(2)
    role.paragraph_format.keep_with_next = True


def _add_resume_content(document: Document, source: str) -> None:
    lines = source.splitlines()
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    if len(nonempty) < 3:
        raise ValueError("Resume source must include name, title, and contact")

    name_index, title_index, contact_index = nonempty[:3]
    name = document.add_paragraph()
    name.paragraph_format.space_after = Pt(2)
    run = name.add_run(lines[name_index].strip())
    run.font.name = "Calibri"
    run.font.size = Pt(20)
    run.font.bold = True
    run.font.color.rgb = RGBColor(0x1F, 0x1F, 0x1F)

    title = document.add_paragraph()
    title.paragraph_format.space_after = Pt(1)
    title_run = title.add_run(lines[title_index].strip())
    title_run.font.name = "Calibri"
    title_run.font.size = Pt(12)
    title_run.font.bold = True
    title_run.font.color.rgb = ACCENT

    contact = document.add_paragraph()
    contact.paragraph_format.space_after = Pt(8)
    contact_run = contact.add_run(lines[contact_index].strip())
    contact_run.font.name = "Calibri"
    contact_run.font.size = Pt(9)

    section_name = ""
    for raw_line in lines[contact_index + 1 :]:
        line = raw_line.strip()
        if not line:
            continue
        if line.isupper() and len(line) <= 60:
            section_name = line
            document.add_paragraph(line.title(), style="Heading 1")
        elif line.startswith("- "):
            document.add_paragraph(line[2:].strip(), style="List Bullet")
        elif section_name == "EXPERIENCE" and " | " in line:
            document.add_paragraph(line, style="Resume Role")
        else:
            document.add_paragraph(line)


def generate() -> None:
    for source_path in sorted(RESUME_DIR.glob("*.txt")):
        document = Document()
        _configure_document(document)
        _add_resume_content(document, source_path.read_text(encoding="utf-8"))
        document.core_properties.title = source_path.stem.replace("-", " ").title()
        document.core_properties.author = "Career Intelligence Platform"
        document.core_properties.subject = "Synthetic test resume"
        document.core_properties.keywords = "synthetic,test fixture"
        document.save(source_path.with_suffix(".docx"))


if __name__ == "__main__":
    generate()
