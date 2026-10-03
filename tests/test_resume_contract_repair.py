"""One value in the wrong shape costs that value, not the resume.

The contract refused the whole upload for any malformed value. A probe of
twenty answers a model plausibly writes - "internship", an empty end date,
"2023-06-01", "Jun 2023", an "associate" degree, "3.8/4.0", 2017.0 for a year,
a missing certifications list - rejected nineteen resumes whose every other
record was sound. Repair rewrites a value with one reading into the contract's
form, drops any other bad optional value, drops a record that lacks a required
field, and still refuses what only the document can answer for.
"""

from __future__ import annotations

import copy
import json
from contextlib import asynccontextmanager

import pytest

from ai_gateway import AIResponse
import career_dna_service.ingestion.resume_pipeline as resume_pipeline

RESUME = """Asha Rao
asha@example.com
EXPERIENCE
Software Engineering Intern, Acme Corp, Jun 2023 - Aug 2023
Built a payments dashboard used by 40 merchants.
Senior Engineer, Beta Labs, 2019 - Present
Cut p95 latency by 35%.
EDUCATION
Associate of Science, City College, 2015 - 2017, GPA 3.8/4.0
SKILLS
Python, SQL
CERTIFICATIONS
AWS Solutions Architect 2021
"""

BASE = {
    "contract_version": "resume_extraction.v2",
    "identity": [{"name_raw": "Asha Rao", "source_evidence": ["Asha Rao"]}],
    "work_history": [
        {"title_raw": "Senior Engineer", "title_confidence": 0.9, "employer_raw": "Beta Labs",
         "start_date": "2019", "end_date": "present", "is_current": True,
         "source_evidence": ["Senior Engineer, Beta Labs, 2019 - Present"]},
        {"title_raw": "Software Engineering Intern", "title_confidence": 0.9,
         "employer_raw": "Acme Corp", "start_date": "2023-06", "end_date": "2023-08",
         "is_current": False,
         "source_evidence": ["Software Engineering Intern, Acme Corp, Jun 2023 - Aug 2023"]},
    ],
    "education": [{"institution_raw": "City College", "degree_type": "other",
                   "field": "Science", "start_year": 2015, "end_year": 2017,
                   "source_evidence": ["Associate of Science, City College, 2015 - 2017, GPA 3.8/4.0"]}],
    "skills": [{"skill_raw": "Python", "source_evidence": ["Python, SQL"]}],
    "achievements": [{"description": "Cut p95 latency by 35%.", "metric_type": "percentage",
                      "metric_value": 35, "metric_unit": "%", "in_role_sequence": 1,
                      "source_evidence": ["Cut p95 latency by 35%."]}],
    "certifications": [{"name": "AWS Solutions Architect",
                        "source_evidence": ["AWS Solutions Architect 2021"]}],
    "additional_evidence": [],
}


def _repaired(mutate):
    extraction = copy.deepcopy(BASE)
    mutate(extraction)
    extraction = resume_pipeline._normalize_extraction(extraction, RESUME)
    validation = resume_pipeline.validate_extraction_contract(extraction)
    assert validation["passed"] is False, "each case must start out refused"
    return resume_pipeline._repair_extraction_contract(extraction, validation, RESUME)


def _setter(section, index, field, value):
    def mutate(extraction):
        extraction[section][index][field] = value
    return mutate


@pytest.mark.parametrize(
    ("section", "index", "field", "written", "kept"),
    [
        ("work_history", 1, "employment_type", "Full-Time", "full_time"),
        ("work_history", 1, "employment_type", "internship", None),
        ("work_history", 1, "employment_type", "", None),
        ("work_history", 1, "end_date", "", None),
        ("work_history", 1, "start_date", "2023-06-01", "2023-06"),
        ("work_history", 1, "start_date", "Jun 2023", "2023-06"),
        ("work_history", 1, "start_date", "06/2023", "2023-06"),
        ("work_history", 1, "start_date", "Summer 2023", "2023"),
        ("work_history", 1, "start_date", "01/06/2023", "2023"),  # day or month first?
        ("work_history", 0, "end_date", "Ongoing", "present"),
        ("work_history", 0, "end_date", "Till Date", "present"),
        ("work_history", 0, "end_date", "2019 - Present", "present"),
        ("work_history", 0, "is_current", "true", True),
        ("work_history", 0, "entry_kind", "job", "employment"),
        ("work_history", 0, "title_confidence", "0.9", 0.9),
        ("work_history", 0, "description", ["Owned the payments API.", "Ran on-call."],
         "Owned the payments API.\nRan on-call."),
        ("work_history", 0, "location_raw", ["Pune"], "Pune"),
        ("work_history", 0, "location_raw", ["Pune", "Remote"], None),
        ("education", 0, "degree_type", "associate", "other"),
        ("education", 0, "degree_type", "B.Tech", "bachelor"),
        ("education", 0, "degree_type", "Master's", "master"),
        ("education", 0, "gpa", "3.8/4.0", 3.8),
        ("education", 0, "end_year", "Present", None),
        ("education", 0, "end_year", 2017.0, 2017),
        ("education", 0, "end_year", "Expected 2017", 2017),
        ("achievements", 0, "metric_type", "currency", "absolute"),
        ("achievements", 0, "metric_type", "%", "percentage"),
        ("achievements", 0, "metric_type", "vibes", None),
        ("achievements", 0, "metric_value", "35%", 35.0),
        ("achievements", 0, "metric_value", "$2M", None),  # two readings: 2 or 2,000,000
        ("achievements", 0, "in_role_sequence", 0, None),
        ("achievements", 0, "in_role_sequence", "1", 1),
        ("skills", 0, "years_mentioned", "5+", 5.0),
        ("skills", 0, "proficiency_inferred", 85, 0.85),
        ("skills", 0, "proficiency_inferred", 1.5, None),
        ("skills", 0, "context_snippets", "Python, SQL", ["Python, SQL"]),
        ("certifications", 0, "year", "2021", 2021),
    ],
)
def test_a_malformed_value_is_rewritten_or_dropped_never_the_resume(
    section, index, field, written, kept,
):
    repaired, validation = _repaired(_setter(section, index, field, written))

    assert validation["passed"] is True
    record = repaired[section][index]
    if kept is None:
        assert field not in record
    else:
        assert record[field] == kept
    # Everything else in the resume is still there.
    assert len(repaired["work_history"]) == 2
    assert repaired["skills"][0]["skill_raw"] == "Python"


def test_a_missing_section_reads_as_empty():
    repaired, validation = _repaired(lambda extraction: extraction.pop("certifications"))

    assert validation["passed"] is True
    assert repaired["certifications"] == []


def test_a_single_record_where_a_list_belongs_is_kept_as_a_list():
    def mutate(extraction):
        extraction["education"] = extraction["education"][0]

    repaired, validation = _repaired(mutate)

    assert validation["passed"] is True
    assert repaired["education"][0]["institution_raw"] == "City College"


def test_a_record_without_a_required_field_is_dropped_and_its_role_link_with_it():
    def mutate(extraction):
        extraction["work_history"][0]["title_raw"] = {"text": "Senior Engineer"}
        extraction["achievements"][0]["in_role_sequence"] = 1

    repaired, validation = _repaired(mutate)

    assert validation["passed"] is True
    assert [role["employer_raw"] for role in repaired["work_history"]] == ["Acme Corp"]
    # The achievement belonged to the dropped role: it is unlinked, not moved
    # onto the role that now holds position 1.
    assert "in_role_sequence" not in repaired["achievements"][0]


def test_repairs_are_recorded_beside_the_errors_the_model_made():
    _repaired_extraction, validation = _repaired(
        _setter("work_history", 1, "employment_type", "internship"),
    )

    assert validation["repairs"] == [
        {"path": "$.work_history[1].employment_type", "action": "dropped_field"},
    ]
    assert [error["path"] for error in validation["repaired_errors"]] == [
        "$.work_history[1].employment_type",
    ]


def test_the_document_is_still_refused_for_what_only_it_can_answer_for():
    extraction = resume_pipeline._normalize_extraction(
        {key: value for key, value in copy.deepcopy(BASE).items() if key != "contract_version"},
        RESUME,
    )
    validation = resume_pipeline.validate_extraction_contract(extraction)

    repaired, result = resume_pipeline._repair_extraction_contract(extraction, validation, RESUME)

    assert result is validation
    assert repaired is extraction
    assert result["passed"] is False


def test_an_unverifiable_evidence_string_is_not_promoted_to_evidence():
    def mutate(extraction):
        extraction["skills"].append({"skill_raw": "Kubernetes", "source_evidence": "Ran Kubernetes"})

    repaired, validation = _repaired(mutate)

    assert validation["passed"] is True
    assert [skill["skill_raw"] for skill in repaired["skills"]] == ["Python"]


# -- Re-readings are held to the same contract -----------------------------------------


def test_a_re_reading_gets_the_same_repair_and_supplies_only_its_records():
    reading = {
        "work_history": [
            {"title_raw": "Senior Engineer", "title_confidence": "0.9",
             "employer_raw": "Beta Labs", "employment_type": "internship",
             "source_evidence": ["Senior Engineer, Beta Labs, 2019 - Present"]},
            {"title_confidence": 0.9, "source_evidence": ["Cut p95 latency by 35%."]},
        ],
    }

    sanitized = resume_pipeline._sanitized_reading(reading, RESUME)

    assert sanitized["work_history"] == [
        {"title_raw": "Senior Engineer", "title_confidence": 0.9,
         "employer_raw": "Beta Labs",
         "source_evidence": ["Senior Engineer, Beta Labs, 2019 - Present"]},
    ]
    assert sanitized["skills"] == []


def test_a_re_reading_that_is_not_an_object_contributes_nothing():
    assert resume_pipeline._sanitized_reading(["not", "an", "object"], RESUME) == {}


# -- End to end ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_internship_resume_uploads_instead_of_failing(monkeypatch):
    extraction = copy.deepcopy(BASE)
    extraction["work_history"][1]["employment_type"] = "internship"
    extraction["work_history"][1]["end_date"] = ""
    extraction["education"][0]["gpa"] = "3.8/4.0"
    writes: list[tuple[str, dict]] = []

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            return AIResponse(
                text=json.dumps(extraction), provider="test", model="test-model",
                input_tokens=10, output_tokens=10, metadata={"estimated_cost_usd": 0.0},
            )

    async def no_snapshot(*_args, **_kwargs):
        return []

    @asynccontextmanager
    async def allow(_person_id, **_kwargs):
        yield 0

    async def capture(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def no_canonical(skills):
        return [(None, 0.0) for _ in skills]

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    monkeypatch.setattr(resume_pipeline.semantic_memory, "person_ingestion_guard", allow)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", no_canonical)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)

    result = await resume_pipeline.ingest_resume("intern-person", RESUME)

    assert result["status"] == "ok"
    contract = result["validation"]["contract"]
    assert {repair["path"] for repair in contract["repairs"]} == {
        "$.work_history[1].employment_type",
        "$.work_history[1].end_date",
        "$.education[0].gpa",
    }
    roles = {params["title_raw"]: params for query, params in writes if "MERGE (r:Role" in query}
    assert roles["Software Engineering Intern"]["employment_type"] is None
    degree = next(params for query, params in writes if "MERGE (d:Degree" in query)
    assert degree["gpa"] == 3.8
