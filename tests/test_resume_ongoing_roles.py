"""A current role is current however the resume says so.

The provenance gate accepted an ongoing role only when its line said
"Present", "Current" or "Now". Most Indian resumes write "Till Date" or
"To Date", so end_date "present" and is_current were dropped as unsupported
there, and the profile showed the person's present job as one they had left.
"""

from __future__ import annotations

import pytest

from career_dna_service.validation.cv_correlation import (
    _current_status_supported,
    _date_value_supported,
    correlate_extraction_to_cv,
)


@pytest.mark.parametrize(
    "line",
    [
        "Senior Engineer, Acme, Jan 2019 - Till Date",
        "Senior Engineer, Acme, 2019 - To Date",
        "Senior Engineer, Acme, 2019 – till now",
        "Senior Engineer, Acme, 2019 - Ongoing",
        "Senior Engineer, Acme (2019 - Present)",
        "Currently Senior Engineer at Acme since 2019",
    ],
)
def test_every_way_of_saying_ongoing_supports_a_current_role(line):
    assert _date_value_supported("present", [line])
    assert _current_status_supported(True, [line], {"end_date": "present"})
    assert _current_status_supported(True, [line], {})


def test_a_role_that_ended_is_still_not_current():
    line = "Senior Engineer, Acme, 2015 - 2018"

    assert not _date_value_supported("present", [line])
    assert not _current_status_supported(True, [line], {"end_date": "present"})


def test_a_till_date_role_passes_the_gate_with_its_end_date_and_status():
    resume = "EXPERIENCE\nSenior Engineer, Acme Corp, Jan 2019 - Till Date\n"
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Senior Engineer",
            "employer_raw": "Acme Corp",
            "start_date": "2019-01",
            "end_date": "present",
            "is_current": True,
            "source_evidence": ["Senior Engineer, Acme Corp, Jan 2019 - Till Date"],
        }],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    correlation = correlate_extraction_to_cv(resume, extraction, allow_legacy_import=False)

    assert correlation["claims_unsupported"] == 0, correlation["unsupported_claims"]
