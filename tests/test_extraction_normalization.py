"""A valid resume must not be rejected over a catch-all label or an explicit null.

Production incident, reproduced here from the real rejection: a QA engineer's
resume extracted cleanly — 3 roles, 40 skills, 9 achievements, all with source
evidence — and was rejected with 6 contract errors, none of which said anything
about the resume:

    $.certifications[2].issuer          invalid_type   expected string, got null
    $.additional_evidence[0..4].category invalid_value  contact / portfolio /
                                                        professional_summary /
                                                        methodology

The prompt tells the model to preserve "portfolio links" verbatim, and the enum
never contained `portfolio`. The model obeyed the prompt; the schema rejected it.
"""

from __future__ import annotations

import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from career_dna_service.ingestion.resume_pipeline import (
    _normalize_extraction,
    validate_extraction_contract,
)


def _evidence(text: str) -> list[str]:
    return [text]


def _production_extraction() -> dict:
    """The shape that production rejected, trimmed to the failing parts."""
    return {
        "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [
            {
                "title_raw": "Senior QA Engineer",
                "source_evidence": _evidence("Senior QA Engineer  |  Pune, India"),
            }
        ],
        "education": [
            {
                "institution_raw": "Savitribai Phule Pune University",
                "source_evidence": _evidence("Savitribai Phule Pune University"),
            }
        ],
        "skills": [
            {
                "skill_raw": "Selenium WebDriver",
                "source_evidence": _evidence("Selenium WebDriver, TestNG"),
            }
        ],
        "achievements": [
            {
                "description": "Cut regression cycle time from 5 days to under 1 day",
                "source_evidence": _evidence("cutting regression cycle time"),
            }
        ],
        "certifications": [
            {
                "name": "ISTQB Certified Tester",
                "issuer": "ISTQB",
                "year": None,
                "source_evidence": _evidence("ISTQB Certified Tester"),
            },
            {
                # No issuer in the resume, so the model emitted an explicit null.
                "name": "Certified Agile Tester Fundamentals",
                "issuer": None,
                "year": None,
                "source_evidence": _evidence("Certified Agile Tester Fundamentals"),
            },
        ],
        "additional_evidence": [
            {
                "category": "contact",
                "text": "Pune, Maharashtra, India",
                "details": {"location": "Pune, Maharashtra, India"},
                "source_evidence": _evidence("Pune, Maharashtra, India"),
            },
            {
                "category": "portfolio",
                "text": "github.com/vrushali-d",
                "details": {"platform": "GitHub"},
                "source_evidence": _evidence("github.com/vrushali-d"),
            },
            {
                "category": "professional_summary",
                "text": "Detail-oriented Software Test Engineer",
                "details": {"years_of_experience": "6+"},
                "source_evidence": _evidence("Detail-oriented Software Test Engineer"),
            },
        ],
    }


def test_the_exact_production_extraction_now_passes_the_contract():
    rejected = validate_extraction_contract(_production_extraction())
    assert not rejected["passed"], "precondition: this shape used to be rejected"

    normalized = _normalize_extraction(_production_extraction())
    result = validate_extraction_contract(normalized)

    assert result["passed"], result["errors"]


def test_an_explicit_null_on_an_optional_field_means_absent():
    normalized = _normalize_extraction(_production_extraction())
    agile = normalized["certifications"][1]

    assert "issuer" not in agile
    # A nullable field keeps its null rather than being silently dropped.
    assert agile["year"] is None
    assert agile["name"] == "Certified Agile Tester Fundamentals"


def test_a_known_summary_alias_keeps_its_meaning():
    normalized = _normalize_extraction(_production_extraction())
    categories = [item["category"] for item in normalized["additional_evidence"]]

    # `portfolio` and `contact` are now first-class; the prompt names them.
    assert categories[0] == "contact"
    assert categories[1] == "portfolio"
    # The provider used this label in the production incident. It has an exact
    # contract equivalent, so degrading it to "other" made the resume summary
    # disappear from the Professional Summary panel even though it was stored.
    assert categories[2] == "summary"


def test_the_substance_of_a_coerced_item_is_never_altered():
    original = _production_extraction()["additional_evidence"][2]
    normalized = _normalize_extraction(_production_extraction())
    coerced = normalized["additional_evidence"][2]

    assert coerced["text"] == original["text"]
    assert coerced["details"] == original["details"]
    assert coerced["source_evidence"] == original["source_evidence"]


def test_an_invented_category_of_any_shape_is_absorbed():
    """"Handle any resume" means an unseen label can never reject one."""
    extraction = _production_extraction()
    for invented in ("patents", "security_clearance", "military_service", "hobbies"):
        extraction["additional_evidence"] = [
            {
                "category": invented,
                "text": "something unusual",
                "details": {},
                "source_evidence": _evidence("something unusual"),
            }
        ]
        normalized = _normalize_extraction(extraction)
        result = validate_extraction_contract(normalized)
        assert result["passed"], (invented, result["errors"])
        assert normalized["additional_evidence"][0]["category"] == "other"


def test_a_missing_required_field_is_still_rejected():
    """Normalisation must not become a way to smuggle unprovenanced data in."""
    extraction = _production_extraction()
    extraction["work_history"] = [{"title_raw": "Engineer", "source_evidence": None}]

    result = validate_extraction_contract(_normalize_extraction(extraction))

    assert not result["passed"]
    assert any("source_evidence" in error["path"] for error in result["errors"])


def test_a_required_category_that_is_null_is_still_rejected():
    extraction = _production_extraction()
    extraction["additional_evidence"] = [
        {
            "category": None,
            "text": "orphan",
            "details": {},
            "source_evidence": _evidence("orphan"),
        }
    ]

    result = validate_extraction_contract(_normalize_extraction(extraction))

    assert not result["passed"]


def test_normalisation_leaves_a_already_valid_extraction_untouched():
    extraction = _production_extraction()
    extraction["certifications"] = [
        {
            "name": "ISTQB",
            "issuer": "ISTQB",
            "year": 2020,
            "source_evidence": _evidence("ISTQB"),
        }
    ]
    extraction["additional_evidence"] = [
        {
            "category": "award",
            "text": "Top performer",
            "details": {},
            "source_evidence": _evidence("Top performer"),
        }
    ]

    assert _normalize_extraction(extraction) == extraction


def test_a_non_dict_extraction_is_returned_unchanged():
    assert _normalize_extraction("not an object") == "not an object"
    assert _normalize_extraction(None) is None
