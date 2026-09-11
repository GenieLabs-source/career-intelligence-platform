"""A resume full of figures must still upload.

Two failures put a real candidate on their fifth failed upload. The verifier
read only bare digits, so a CV writing "$600K" against an extraction writing
600000 looked like an invented number; and when enough claims were rejected,
quarantine emptied the extraction and the completeness gate reported the
document as omitted. The more measurable someone's career, the more certainly
they could not upload it.
"""

import json

import pytest

from career_dna_service.ingestion import resume_pipeline as rp
from career_dna_service.validation.cv_correlation import (
    correlate_extraction_to_cv,
    number_anchors,
)


@pytest.mark.parametrize(
    ("written", "value"),
    [
        ("$600K", 600000.0),
        ("~$600K", 600000.0),
        ("$ 300k", 300000.0),
        ("30M+", 30000000.0),
        ("30Mn+", 30000000.0),
        ("$4.2M+", 4200000.0),
        ("~$4Mn+", 4000000.0),
        ("$21K", 21000.0),
        ("$500K", 500000.0),
        ("2 lakh", 200000.0),
        ("3 cr", 30000000.0),
    ],
)
def test_a_figure_written_with_a_magnitude_is_read_at_full_size(written, value):
    """"$600K" and 600000 name the same money."""
    assert f"{value:.15g}" in number_anchors(written)


@pytest.mark.parametrize(
    "text",
    ["B2B markets", "n8n workflows", "N8N", "MBA", "Apr 2014\nBachelor", "B2G"],
)
def test_letters_around_digits_are_not_magnitudes(text):
    """The guard that keeps "B2B" from being two billion must stay."""
    assert all(len(anchor) < 7 for anchor in number_anchors(text))


def test_a_scaled_metric_is_supported_by_the_line_that_states_it():
    source = (
        "Delivered measurable business impact by reducing customer acquisition "
        "cost by 86%, managing marketing investments exceeding $600K, and "
        "leading integrated brand campaigns reaching 30M+ users."
    )
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [
            {
                "description": "Managed marketing investments exceeding $600K",
                "metric_value": 600000.0,
                "source_evidence": ["managing marketing investments exceeding $600K"],
            }
        ],
        "certifications": [],
        "additional_evidence": [],
    }
    report = correlate_extraction_to_cv(source, extraction)
    unsupported = report.get("unsupported_claims") or []
    offending = [
        failure
        for claim in unsupported
        for failure in (claim.get("evidence_failures") or [])
        if failure.get("field") == "metric_value"
    ]
    assert not offending, offending


def test_quarantine_records_what_it_removed_when_it_removes_everything():
    """Dropping every record must be distinguishable from an empty resume.

    This is the shape that failed in production: nothing survived quarantine,
    so the completeness gate saw an empty extraction and reported the resume as
    omitted.
    """
    source = "Priya Sharma\nBaker, Sunrise Bakery, 2019-2023\nBaked bread daily."
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [
            {
                "title_raw": "Chief Astronaut",
                "employer_raw": "Mars Colony",
                "source_evidence": ["Chief Astronaut at Mars Colony"],
            }
        ],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }
    correlation = correlate_extraction_to_cv(source, extraction)
    survivor, report, dropped = rp._quarantine_unsupported_records(
        source, extraction, correlation
    )

    assert dropped, "the ungrounded record should still be identified"
    # The graph still receives nothing ungrounded - that is not negotiable.
    assert rp._material_record_total(survivor) == 0
    # But the pipeline now knows the difference between "this resume was empty"
    # and "verification removed everything", and carries what it found so the
    # caller can report it instead of blaming the candidate's file.
    assert report["quarantine_reverted"] is True
    preserved = report["preserved_unverified"]
    assert rp._material_record_total(preserved) == 1
    assert preserved["work_history"][0]["provenance_verified"] is False


def test_a_record_that_survives_quarantine_is_not_flagged():
    """Reverting is the exception; a grounded resume is untouched."""
    source = "Priya Sharma\nBaker at Sunrise Bakery, 2019-2023."
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [
            {
                "title_raw": "Baker",
                "employer_raw": "Sunrise Bakery",
                "source_evidence": ["Baker at Sunrise Bakery"],
            }
        ],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }
    correlation = correlate_extraction_to_cv(source, extraction)
    survivor, report, dropped = rp._quarantine_unsupported_records(
        source, extraction, correlation
    )
    assert not report.get("quarantine_reverted")
    assert "provenance_verified" not in survivor["work_history"][0]
