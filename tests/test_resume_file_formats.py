"""Any resume a person actually has reaches the extraction as the text it says.

A resume arrives as whatever its author's tools wrote: a Word 97 .doc from an
old template, an .odt from LibreOffice, an RTF, a page saved from a browser, a
text file in UTF-16, a file whose name lies about what it is. Each of these used
to be refused or read as noise. The fixtures under tests/fixtures/resumes are
the same resume as test-resumes/01-senior-backend-engineer.docx, converted by
macOS textutil, so every reader can be held to the .docx reading of it.
"""

from __future__ import annotations

import io
import shutil
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi import BackgroundTasks, HTTPException, UploadFile
from starlette.datastructures import Headers

import career_dna_service.main as career_main
from career_dna_service import cache
from career_dna_service.ingestion.file_parser import (
    NeedsTranscription,
    _extract_docx,
    detect_format,
    extract_text_from_bytes,
    normalize_resume_text,
)
from career_dna_service.ingestion.office_formats import read_doc
from career_dna_service.ingestion.text_formats import decode_text, read_html, read_rtf
from career_dna_service.validation.cv_correlation import quote_found_in_source
from tests.test_resume_upload_api import (
    CLAIM_ID,
    CLAIM_STARTED_AT_US,
    _install_durable_handoff,
    _noop_authorize,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "resumes"
REFERENCE_DOCX = ROOT / "test-resumes" / "01-senior-backend-engineer.docx"


def _reference_lines() -> list[str]:
    return extract_text_from_bytes(REFERENCE_DOCX.read_bytes(), "docx").splitlines()


# -- Every format reads as the same resume -----------------------------------------


@pytest.mark.parametrize("fmt", ["doc", "odt", "rtf"])
def test_each_format_reads_the_same_lines_as_the_docx(fmt):
    data = (FIXTURES / f"senior_backend_engineer.{fmt}").read_bytes()

    assert detect_format(f"resume.{fmt}", "", data) == fmt
    assert extract_text_from_bytes(data, fmt).splitlines() == _reference_lines()


def test_html_reads_as_the_lines_a_browser_shows():
    page = (
        b"<!DOCTYPE html><html><head><title>CV</title><style>p{color:red}</style>"
        b"<script>var tracking = 1;</script></head><body>"
        b"<h1>Asha Rao</h1><p><b>Senior</b> Engineer at <a href='#'>Acme</a></p>"
        b"<ul><li>Cut latency by 35%</li><li>Led 12 engineers</li></ul>"
        b"<p>Pune<br>India</p></body></html>"
    )

    assert detect_format("cv.html", "text/html", page) == "html"
    assert read_html(page).splitlines() == [
        "Asha Rao",
        "Senior Engineer at Acme",
        "Cut latency by 35%",
        "Led 12 engineers",
        "Pune",
        "India",
    ]


# -- Names lie; the bytes do not ---------------------------------------------------


def test_a_doc_renamed_docx_is_read_as_the_doc_it_is():
    data = (FIXTURES / "senior_backend_engineer.doc").read_bytes()

    fmt = detect_format(
        "resume.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data,
    )

    assert fmt == "doc"
    assert extract_text_from_bytes(data, fmt).splitlines() == _reference_lines()


def test_content_decides_the_format_before_the_name():
    pdf = b"%PDF-1.4\n%binary"
    docx = REFERENCE_DOCX.read_bytes()

    assert detect_format("resume", "application/octet-stream", pdf) == "pdf"
    assert detect_format("resume.pdf", "application/pdf", docx) == "docx"
    assert detect_format("photo", "", b"\xff\xd8\xff\xe0rest") == "jpeg"
    assert detect_format("photo.png", "", b"\x89PNG\r\n\x1a\nrest") == "png"
    assert detect_format("x", "", b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"
    assert detect_format("notes", "", b"\xef\xbb\xbf{\\rtf1\\ansi hi}") == "rtf"
    # Unrecognisable content falls back to the name, then the MIME type.
    assert detect_format("resume.txt", "", b"Plain words") == "txt"
    assert detect_format("resume", "text/plain; charset=utf-8", b"Plain") == "txt"
    assert detect_format("resume.pages", "", b"PK\x03\x04junk") is None


# -- Text in the encoding it was written in ----------------------------------------


@pytest.mark.parametrize(
    "encoded",
    [
        "Résumé – Zoë Müller".encode("utf-8"),
        "Résumé – Zoë Müller".encode("utf-8-sig"),
        "Résumé – Zoë Müller".encode("utf-16"),
        "Résumé – Zoë Müller".encode("utf-16-le"),
        "Résumé – Zoë Müller".encode("utf-16-be"),
        "Résumé – Zoë Müller".encode("cp1252"),
    ],
)
def test_text_files_decode_in_their_own_encoding(encoded):
    assert decode_text(encoded).lstrip("﻿") == "Résumé – Zoë Müller"


# -- RTF --------------------------------------------------------------------------


def test_rtf_reads_unicode_escapes_once_and_joins_an_emoji_pair():
    rtf = (
        b"{\\rtf1\\ansi\\ansicpg1252\\uc1{\\fonttbl{\\f0 Arial;}}"
        b"{\\*\\generator Writer;}"
        b"Caf\\'e9 \\u8212? team\\par\n"
        b"Rocket \\u-10179?\\u-8576?\\par\n"
        b"{\\field{\\*\\fldinst HYPERLINK \"mailto:a@b.co\"}{\\fldrslt a@b.co}}\\par\n"
        b"Tab\\tab end}"
    )

    text = normalize_resume_text(read_rtf(rtf))

    assert text.splitlines() == [
        "Café — team",
        "Rocket \U0001f680",
        "a@b.co",
        "Tab\tend",
    ]
    text.encode("utf-8")  # a lone surrogate would raise here


def test_a_file_that_only_claims_to_be_rtf_is_a_readable_refusal():
    with pytest.raises(ValueError) as refusal:
        read_rtf(b"not rtf at all")
    assert ".docx or PDF" in str(refusal.value)


# -- Word 97 binary ------------------------------------------------------------------


def test_a_password_protected_doc_is_named_as_such(tmp_path):
    olefile = pytest.importorskip("olefile")
    copy = tmp_path / "locked.doc"
    shutil.copy(FIXTURES / "senior_backend_engineer.doc", copy)
    with olefile.OleFileIO(str(copy), write_mode=True) as ole:
        stream = bytearray(ole.openstream("WordDocument").read())
        stream[0x0B] |= 0x01  # fEncrypted: bit 8 of the little-endian flags at 0x0A
        ole.write_stream("WordDocument", bytes(stream))

    with pytest.raises(ValueError) as refusal:
        read_doc(copy.read_bytes())
    assert "password-protected" in str(refusal.value)


def test_a_damaged_doc_says_to_save_it_again():
    with pytest.raises(ValueError) as refusal:
        read_doc(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600)
    assert ".docx" in str(refusal.value)


# -- DOCX runs Word nests inside containers ------------------------------------------


def _wrapped(paragraph, tag: str, **attributes) -> None:
    container = OxmlElement(tag)
    for name, value in attributes.items():
        container.set(qn(name), value)
    target = container
    if tag == "w:sdt":
        target = OxmlElement("w:sdtContent")
        container.append(target)
    runs = [run for run in paragraph._p if run.tag == qn("w:r")]
    for run in runs:
        paragraph._p.remove(run)
        target.append(run)
    paragraph._p.append(container)


def _docx(document) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_text_inside_inline_containers_is_read():
    """A template's name and contact fields are inline content controls."""
    doc = Document()
    _wrapped(doc.add_paragraph("Asha Rao"), "w:sdt")
    _wrapped(doc.add_paragraph("Pune, Maharashtra"), "w:smartTag", **{"w:uri": "u", "w:element": "City"})
    _wrapped(doc.add_paragraph("Led a team of 12"), "w:ins", **{"w:id": "1", "w:author": "a"})
    _wrapped(
        doc.add_paragraph("asha@example.com"),
        "w:fldSimple",
        **{"w:instr": "HYPERLINK mailto:asha@example.com"},
    )

    assert _extract_docx(_docx(doc)).splitlines() == [
        "Asha Rao",
        "Pune, Maharashtra",
        "Led a team of 12",
        "asha@example.com",
    ]


def test_an_unfilled_template_field_is_not_read_as_the_resume():
    doc = Document()
    doc.add_paragraph("Asha Rao")
    placeholder = doc.add_paragraph("Click or tap here to enter text.")
    _wrapped(placeholder, "w:sdt")
    sdt = placeholder._p[-1]
    properties = OxmlElement("w:sdtPr")
    properties.append(OxmlElement("w:showingPlcHdr"))
    sdt.insert(0, properties)

    assert _extract_docx(_docx(doc)).splitlines() == ["Asha Rao"]


def test_deleted_and_moved_away_text_is_not_read():
    doc = Document()
    kept = doc.add_paragraph("Kept line")
    removed = doc.add_paragraph("Old line")
    _wrapped(removed, "w:moveFrom", **{"w:id": "2", "w:author": "a"})
    del kept

    assert _extract_docx(_docx(doc)).splitlines() == ["Kept line"]


# -- One normalisation for the model and the gate ------------------------------------


def test_normalisation_folds_what_a_pdf_stores_and_a_model_does_not_write():
    raw = "Led ﬁnancial planning\r\nCut staﬀ costs\rdevel­opment​ of APIs\x00\x07…"

    text = normalize_resume_text(raw)

    assert text == "Led financial planning\nCut staff costs\ndevelopment of APIs..."
    # The quote a model writes is now found in the text the gate checks.
    assert quote_found_in_source(text, "Led financial planning")
    assert quote_found_in_source(text, "development of APIs")


def test_a_lone_surrogate_cannot_reach_the_fingerprint():
    text = normalize_resume_text("Name \ud83d broken")

    assert text == "Name � broken"
    text.encode("utf-8")


def test_the_sample_text_resumes_are_unchanged_by_normalisation():
    for path in sorted((ROOT / "test-resumes").glob("*.txt")):
        original = path.read_text(encoding="utf-8")
        assert extract_text_from_bytes(path.read_bytes(), "txt") == original.strip()


# -- Scans and photos are named for what they are ------------------------------------


def test_a_photo_needs_reading_rather_than_parsing():
    with pytest.raises(NeedsTranscription) as needs:
        extract_text_from_bytes(b"\xff\xd8\xff\xe0rest", "jpeg")

    assert needs.value.media_type == "image/jpeg"
    # Still a ValueError, so a caller that cannot read pictures refuses it with
    # a message the person can act on.
    assert isinstance(needs.value, ValueError)
    assert "photo or scan" in str(needs.value)


# -- The upload accepts what the parser reads ----------------------------------------


async def _accepted_upload(monkeypatch, *, filename: str, content_type: str, data: bytes) -> list:
    calls = _install_durable_handoff(monkeypatch)

    async def identity_epoch(_person_id):
        return 0

    async def claim_job(_person_id, job, *, retry=False):
        return {
            "action": "start",
            "job": {
                **job,
                "status": "processing",
                "attempt": 1,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
            },
            "reason": "new",
        }

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    monkeypatch.setattr("memory.semantic.person_identity_epoch", identity_epoch)
    monkeypatch.setattr(cache, "claim_resume_job", claim_job)

    response = await career_main.upload_resume_file(
        BackgroundTasks(),
        person_id="format-person",
        file=UploadFile(
            file=io.BytesIO(data),
            filename=filename,
            headers=Headers({"content-type": content_type}),
        ),
        upload_order=1,
        identity_epoch=0,
    )
    assert response.status_code == 202
    return calls["persist"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("resume.doc", "application/msword"),
        ("resume.odt", "application/vnd.oasis.opendocument.text"),
        ("resume.rtf", "application/rtf"),
    ],
)
async def test_an_upload_in_each_format_is_queued_with_its_text(
    monkeypatch, filename, content_type,
):
    data = (FIXTURES / f"senior_backend_engineer.{filename.rsplit('.', 1)[1]}").read_bytes()

    persisted = await _accepted_upload(
        monkeypatch, filename=filename, content_type=content_type, data=data,
    )

    assert persisted[0]["resume_text"].splitlines() == _reference_lines()
    assert persisted[0]["fmt"] == filename.rsplit(".", 1)[1]


@pytest.mark.asyncio
async def test_an_unknown_format_names_what_can_be_uploaded(monkeypatch):
    async def identity_epoch(_person_id):
        return 0

    monkeypatch.setattr("memory.semantic.person_identity_epoch", identity_epoch)

    with pytest.raises(HTTPException) as refusal:
        await career_main.upload_resume_file(
            BackgroundTasks(),
            person_id="format-person",
            file=UploadFile(
                file=io.BytesIO(b"PK\x03\x04not a document"),
                filename="resume.pages",
                headers=Headers({"content-type": "application/octet-stream"}),
            ),
            upload_order=1,
            identity_epoch=0,
        )

    assert refusal.value.status_code == 415
    assert "Word (.docx or .doc)" in refusal.value.detail


@pytest.mark.asyncio
async def test_an_oversized_upload_is_refused_without_reading_it_whole(monkeypatch):
    from career_dna_service.ingestion.file_parser import MAX_BYTES

    requested: list[int] = []

    class HugeUpload:
        filename = "resume.pdf"
        content_type = "application/pdf"

        async def read(self, size=-1):
            requested.append(size)
            return b"x" * (MAX_BYTES + 1 if size < 0 else size)

    async def identity_epoch(_person_id):
        return 0

    monkeypatch.setattr("memory.semantic.person_identity_epoch", identity_epoch)

    with pytest.raises(HTTPException) as refusal:
        await career_main.upload_resume_file(
            BackgroundTasks(),
            person_id="format-person",
            file=HugeUpload(),
            upload_order=1,
            identity_epoch=0,
        )

    assert refusal.value.status_code == 413
    assert requested == [MAX_BYTES + 1]
