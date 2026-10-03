"""A gate pass folds the resume's typography once, not once per search.

Every excerpt search in the provenance gate folded the whole resume again -
two thousand times in one pass over a ten-thousand-character resume, four
fifths of the gate's CPU. Inside a pass the folded text is now computed once;
the memo ends with the pass, so no resume text outlives the work it was for.
"""

from __future__ import annotations

import json

import career_dna_service.validation.cv_correlation as cv
from career_dna_service.ingestion import resume_pipeline

RESUME = (
    "Asha Rao\nEXPERIENCE\n"
    "Senior Engineer, Beta Labs, 2019 – Present\n"
    "Cut p95 latency by 35% for the payments API.\n"
    "Engineer, Alpha Co, 2015 – 2018\n"
    "Shipped a billing system serving 1M users.\n"
    "SKILLS\nPython, SQL, Kubernetes\n"
) + "Additional line of context for a longer document.\n" * 40
EXTRACTION = {
    "contract_version": "resume_extraction.v2",
    "work_history": [
        {"title_raw": "Senior Engineer", "employer_raw": "Beta Labs", "start_date": "2019",
         "end_date": "present", "source_evidence": ["Senior Engineer, Beta Labs, 2019 - Present"]},
        {"title_raw": "Engineer", "employer_raw": "Alpha Co", "start_date": "2015",
         "end_date": "2018", "source_evidence": ["Engineer, Alpha Co, 2015 - 2018"]},
    ],
    "achievements": [
        {"description": "Cut p95 latency by 35% for the payments API.", "in_role_sequence": 1,
         "metric_type": "percentage", "metric_value": 35, "metric_unit": "%",
         "source_evidence": ["Cut p95 latency by 35% for the payments API."]},
    ],
    "skills": [{"skill_raw": "Python", "source_evidence": ["Python, SQL, Kubernetes"]}],
    "education": [], "certifications": [], "additional_evidence": [],
}


def _gate() -> str:
    normalized = resume_pipeline._normalize_extraction(EXTRACTION, RESUME)
    correlation = cv.correlate_extraction_to_cv(RESUME, normalized, allow_legacy_import=False)
    survivor, report, dropped = resume_pipeline._quarantine_unsupported_records(
        RESUME, normalized, correlation,
    )
    return json.dumps([normalized, correlation, survivor, report, dropped], sort_keys=True, default=str)


def test_a_pass_folds_the_resume_once(monkeypatch):
    folds: list[int] = []
    real_fold = cv._fold_typography

    def counting_fold(text):
        if text == RESUME:
            folds.append(1)
        return real_fold(text)

    monkeypatch.setattr(cv, "_fold_typography", counting_fold)

    with cv.one_gate_pass():
        _gate()

    assert len(folds) == 1


def test_the_memo_ends_with_the_pass():
    assert cv._PASS_FOLDS.get() is None
    with cv.one_gate_pass():
        outer = cv._PASS_FOLDS.get()
        cv._folded_haystack(RESUME)
        with cv.one_gate_pass():  # a nested pass shares the outer memo
            assert cv._PASS_FOLDS.get() is outer
        assert RESUME in outer
    assert cv._PASS_FOLDS.get() is None


def test_folding_once_changes_nothing_but_the_time(monkeypatch):
    with cv.one_gate_pass():
        memoized = _gate()
    monkeypatch.setattr(cv, "_folded_haystack", cv._fold_typography)

    assert _gate() == memoized
