from __future__ import annotations

import json
from pathlib import Path

import pytest

from career_dna_service.ingestion.file_parser import extract_text_from_bytes


TEST_RESUME_DIR = Path(__file__).resolve().parents[1] / "test-resumes"


def test_test_resume_sources_exist_and_have_expected_signals():
    source_files = sorted(TEST_RESUME_DIR.glob("*.txt"))
    expected = json.loads(
        (TEST_RESUME_DIR / "expected-signals.json").read_text(encoding="utf-8")
    )

    assert len(source_files) >= 5
    assert {path.stem for path in source_files} == set(expected)
    for path in source_files:
        text = path.read_text(encoding="utf-8")
        for signal in expected[path.stem]["expected_signals"]:
            assert signal in text


def test_test_resume_content_does_not_contain_model_directed_test_instructions():
    forbidden = (
        "for testing",
        "tests should",
        "ingestion layer",
        "canonical model",
        "prove it does not",
    )

    for path in TEST_RESUME_DIR.glob("*.txt"):
        text = path.read_text(encoding="utf-8").casefold()
        assert all(phrase not in text for phrase in forbidden), path.name


def test_test_resume_docx_files_are_upload_parser_readable():
    pytest.importorskip("docx")

    docx_files = sorted(TEST_RESUME_DIR.glob("*.docx"))
    assert len(docx_files) >= 5

    for path in docx_files:
        text = extract_text_from_bytes(path.read_bytes(), "docx")
        assert len(text) > 500
        assert "career interests" in text.casefold()
