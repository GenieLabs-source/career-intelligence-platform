from __future__ import annotations

import json
import pathlib
from contextlib import asynccontextmanager

import pytest

from ai_gateway import AIResponse
import career_dna_service.ingestion.resume_pipeline as resume_pipeline


@pytest.fixture(autouse=True)
def _no_existing_snapshot(monkeypatch):
    async def no_snapshot(*args, **kwargs):
        return []

    @asynccontextmanager
    async def allow_ingestion(_person_id):
        yield

    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_ingestion_guard",
        allow_ingestion,
    )


def _gateway(raw: str, *, input_tokens: int = 13, output_tokens: int = 7):
    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(
                text=raw,
                provider="quality-test-provider",
                model="quality-test-model",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                metadata={"estimated_cost_usd": 0.004},
            )

    return FakeGateway()


def _v2_extraction() -> dict:
    return {
        "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }


@pytest.mark.asyncio
async def test_wrong_nested_types_are_a_controlled_billed_quality_failure(monkeypatch):
    extraction = {
        "work_history": [{
            "title_raw": ["Senior Engineer"],
            "title_confidence": "0.95",
        }],
        "education": {"institution_raw": "Not an array"},
        "skills": [{
            "skill_raw": "Python",
            "context_snippets": {"text": "Not an array"},
        }],
        "achievements": [],
        "certifications": [],
    }
    writes = []

    async def unexpected_write(statements):
        writes.append(statements)

    async def unexpected_canonicalization(skills):
        raise AssertionError("canonicalization must not run after contract failure")

    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", unexpected_write)
    monkeypatch.setattr(
        resume_pipeline,
        "canonicalize_batch",
        unexpected_canonicalization,
    )

    result = await resume_pipeline.ingest_resume("bad-contract", "Senior Engineer")

    assert result["status"] == "error"
    assert result["reason"] == "extraction_contract_failed"
    assert result["graph_status"] == "not_written"
    assert result["tokens_used"] == 20
    assert result["estimated_cost_usd"] == 0.004
    assert result["validation"]["status"] == "failed"
    assert result["validation"]["correlation"]["status"] == "not_run"
    error_paths = {
        error["path"]
        for error in result["validation"]["contract"]["errors"]
    }
    assert {
        "$.work_history[0].title_raw",
        "$.work_history[0].title_confidence",
        "$.education",
        "$.skills[0].context_snippets",
    } <= error_paths
    assert result["diagnostics"]["resume_text"] == "Senior Engineer"
    assert result["diagnostics"]["parsed_extraction"] == extraction
    assert writes == []


@pytest.mark.asyncio
async def test_nonfinite_confidence_is_rejected_without_breaking_json_response(monkeypatch):
    extraction = {
        "work_history": [],
        "education": [],
        "skills": [{
            "skill_raw": "Python",
            "canonical_confidence": float("nan"),
            "proficiency_inferred": 0.8,
            "proficiency_confidence": 0.9,
            "context_snippets": [],
        }],
        "achievements": [],
        "certifications": [],
    }
    writes = []

    async def unexpected_write(statements):
        writes.append(statements)

    raw = json.dumps(extraction)
    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(raw))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", unexpected_write)

    result = await resume_pipeline.ingest_resume("nonfinite", "Python engineer")

    errors = result["validation"]["contract"]["errors"]
    assert result["reason"] == "extraction_contract_failed"
    assert any(
        error["path"] == "$.skills[0].canonical_confidence"
        and error["code"] == "nonfinite_number"
        for error in errors
    )
    assert result["diagnostics"]["parsed_extraction"]["skills"][0][
        "canonical_confidence"
    ] == {"nonfinite_number": "NaN"}
    json.dumps(result, allow_nan=False)
    assert writes == []


@pytest.mark.asyncio
async def test_all_unknown_values_and_late_miscellaneous_data_are_preserved(monkeypatch):
    resume_text = (
        "Example Institute issued Source Systems Certificate in 2024. "
        "Late source detail. Explicit miscellaneous values: false and 0."
    )
    unknown_values = {
        "empty_string": "",
        "null_value": None,
        "empty_list": [],
        "empty_object": {},
        "false_value": False,
        "zero_value": 0,
    }
    extraction = {
        "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [{
            "name": "Source Systems Certificate",
            "issuer": "Example Institute",
            "year": 2024,
            "late_miscellaneous": unknown_values,
            "source_evidence": [resume_text],
        }],
        "additional_evidence": [{
            "category": "other",
            "text": (
                "Late source detail. "
                "Explicit miscellaneous values: false and 0."
            ),
            "details": unknown_values,
            "late_flag": False,
            "source_evidence": [resume_text],
        }],
        "provider_tail": {
            **unknown_values,
            "source_evidence": [resume_text],
        },
    }
    writes: list[tuple[str, dict]] = []

    async def capture_writes(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture_writes)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)

    result = await resume_pipeline.ingest_resume(
        "lossless-unknowns",
        resume_text,
    )

    assert result["status"] == "ok"
    assert result["validation"]["status"] == "passed"
    assert result["validation"]["contract"]["unknown_field_count"] == 3
    assert result["additional_evidence"] == 3

    evidence_data = [
        json.loads(params["data_json"])
        for query, params in writes
        if "MERGE (ae:AdditionalEvidence" in query
    ]
    assert any(
        all(item.get(key) == value for key, value in unknown_values.items())
        and item.get("details") == unknown_values
        and item.get("additional_fields") == {
            "late_flag": False,
            "source_evidence": [resume_text],
        }
        for item in evidence_data
    )
    assert any(
        item == {
            "provider_tail": {
                **unknown_values,
                "source_evidence": [resume_text],
            }
        }
        for item in evidence_data
    )
    assert any(
        item == {"index": 1, "late_miscellaneous": unknown_values}
        for item in evidence_data
    )


@pytest.mark.asyncio
async def test_hallucinated_material_claim_is_rejected_by_runtime_provenance(monkeypatch):
    extraction = _v2_extraction()
    extraction["skills"] = [{
        "skill_raw": "Kubernetes",
        "canonical_confidence": 0.95,
        "proficiency_inferred": 0.9,
        "proficiency_confidence": 0.9,
        "years_mentioned": 5,
        "context_snippets": ["Built Python services for payment processing."],
        "source_evidence": ["Built Python services for payment processing."],
    }]
    writes = []

    async def unexpected_write(statements):
        writes.append(statements)

    async def unexpected_canonicalization(skills):
        raise AssertionError("unsupported claims must not be canonicalized")

    resume_text = "Built Python services for payment processing. Improved latency by 20%."
    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", unexpected_write)
    monkeypatch.setattr(
        resume_pipeline,
        "canonicalize_batch",
        unexpected_canonicalization,
    )

    result = await resume_pipeline.ingest_resume("hallucinated", resume_text)

    # The claim is refused; the resume is not. One skill the model could not
    # ground used to cost the candidate the whole document - the role, the
    # dates, the employer, all of it - and they were told to fix a file that
    # was never wrong. Dropping the claim is the whole of the correct response.
    assert result["status"] != "error"

    # What matters is unchanged: the hallucination never reached the graph.
    # canonicalize_batch raises if it is called, so an unsupported skill that
    # got this far would fail here rather than be written.
    assert result["skills_written"] == 0
    assert result["quarantined_records"] >= 1
    correlation = result["validation"]["correlation"]
    assert correlation["enforced"] is True
    # The recheck is clean because the bad claim is gone, not because it was
    # never made: quarantined_records counts what had to be removed to get here.
    assert correlation["claims_unsupported"] == 0


@pytest.mark.asyncio
async def test_supported_v2_extraction_returns_runtime_validation_metadata(monkeypatch):
    resume_text = (
        "Senior Platform Engineer at Acme Labs from 2021 to present, "
        "full-time in Remote. Platform engineering."
    )
    extraction = _v2_extraction()
    extraction["work_history"] = [{
        "title_raw": "Senior Platform Engineer",
        "title_canonical": "Senior Platform Engineer",
        "title_confidence": 0.96,
        "employer_raw": "Acme Labs",
        "employer_canonical": "Acme Labs",
        "employer_confidence": 0.95,
        "start_date": "2021",
        "end_date": "present",
        "is_current": True,
        "employment_type": "full_time",
        "location_raw": "Remote",
        "description": "Platform engineering.",
        "source_evidence": [resume_text],
    }]
    writes: list[tuple[str, dict]] = []

    async def capture_writes(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture_writes)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)

    result = await resume_pipeline.ingest_resume("supported", resume_text)

    assert result["status"] == "ok"
    assert result["validation"]["status"] == "passed"
    correlation = result["validation"]["correlation"]
    assert correlation["mode"] == "enforced"
    assert correlation["claims_supported"] == 1
    evidence = correlation["supported_claims"][0]["evidence"][0]
    assert resume_text[evidence["start"]:evidence["end"]] == resume_text

    source_params = next(
        params for query, params in writes if "MERGE (source:ResumeSource" in query
    )
    stored_validation = json.loads(source_params["validation_json"])
    assert stored_validation["status"] == "passed"
    assert stored_validation["correlation"]["source"]["sha256"] == result[
        "resume_fingerprint"
    ]


@pytest.mark.asyncio
async def test_v2_does_not_require_ai_to_invent_absent_optional_fields(monkeypatch):
    resume_text = "Senior Backend Engineer at FinGrid."
    extraction = _v2_extraction()
    extraction["work_history"] = [{
        "title_raw": "Senior Backend Engineer",
        "title_confidence": 0.96,
        "employer_raw": "FinGrid",
        "source_evidence": [resume_text],
    }]
    writes: list[tuple[str, dict]] = []

    async def capture_writes(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture_writes)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)

    result = await resume_pipeline.ingest_resume("sparse-supported", resume_text)

    assert result["status"] == "ok"
    assert result["validation"]["status"] == "passed"
    role_params = next(params for query, params in writes if "MERGE (r:Role" in query)
    assert role_params["start_date"] is None
    assert role_params["end_date"] is None
    assert role_params["description"] == ""


@pytest.mark.asyncio
async def test_substantive_resume_cannot_commit_an_empty_ai_extraction(monkeypatch):
    extraction = _v2_extraction()
    writes = []

    async def unexpected_write(statements):
        writes.append(statements)

    resume_text = (
        "Quenched niobium resonators for cryogenic measurements. "
        "Authored the Helios migration utility for 25 client teams."
    )
    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", unexpected_write)

    result = await resume_pipeline.ingest_resume("empty-ai-output", resume_text)

    assert result["status"] == "error"
    assert result["reason"] == "incomplete_resume_extraction"
    assert result["graph_status"] == "not_written"
    assert result["validation"]["correlation"]["claims_unsupported"] == 0
    completeness = result["validation"]["correlation"]["completeness"]
    assert completeness["passed"] is False
    assert completeness["method"] == "dynamic_reverse_source_coverage"
    assert "no_material_records" in completeness["failure_reasons"]
    assert writes == []


@pytest.mark.asyncio
async def test_canonical_metadata_is_derived_while_graph_identity_uses_raw_source(
    monkeypatch,
):
    resume_text = "Sr. SWE at Acme Corp."
    extraction = _v2_extraction()
    extraction["work_history"] = [{
        "title_raw": "Sr. SWE",
        "title_canonical": "Senior Software Engineer",
        "title_confidence": 0.96,
        "employer_raw": "Acme Corp",
        "employer_canonical": "Acme Corporation",
        "employer_confidence": 0.94,
        "source_evidence": [resume_text],
    }]
    writes: list[tuple[str, dict]] = []

    async def capture_writes(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", _gateway(json.dumps(extraction)))
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture_writes)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)

    result = await resume_pipeline.ingest_resume("derived-canonical", resume_text)

    assert result["status"] == "ok"
    role_query, role_params = next(
        (query, params) for query, params in writes if "MERGE (r:Role" in query
    )
    assert role_params["employer_id"] == resume_pipeline._canonical_id(
        "employer",
        "Acme Corp",
    )
    assert role_params["employer_id"] != resume_pipeline._canonical_id(
        "employer",
        "Acme Corporation",
    )
    assert "title_canonical_provenance" in role_query
    assert "name_canonical_provenance" in role_query
    assert all(
        claim["source_fact"] is False
        for claim in result["validation"]["correlation"]["derived_claims"]
    )


# -- Determinism, and failing one part instead of the document ----------------
#
# The same resume was accepted on one run and refused on the next, for a number
# the model happened not to carry through. Two causes: extraction sent no
# temperature at all, so it ran at whatever the provider samples at; and
# completeness was the one all-or-nothing check left in a path that otherwise
# drops a bad field rather than the record, and a bad record rather than the
# resume.


@pytest.mark.asyncio
async def test_extraction_asks_for_the_same_answer_every_time(monkeypatch):
    """Copying a document into a schema has one right answer.

    Every reading of a resume - the first pass, a re-read of a section that
    lost records, and the lines nothing accounted for - goes through one call
    shape, so the terms that shape holds are asserted once, here.
    """
    seen: dict = {}

    class Recording:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            seen.update(kwargs)
            return AIResponse(
                text="{}",
                provider="test",
                model="test-model",
                input_tokens=1,
                output_tokens=1,
                metadata={"estimated_cost_usd": 0.0},
            )

    monkeypatch.setattr(resume_pipeline, "gateway", Recording())
    await resume_pipeline._extraction_generate("extraction", "prompt", "resume")

    assert seen["temperature"] == 0.0
    # Thinking is billed as output and drawn from the same ceiling the JSON
    # needs, so a transcription task asks for none of it.
    assert seen["reasoning"] is False


def test_a_coverage_shortfall_preserves_the_lines_behind_it():
    """The uncovered text is copied out of the resume, not invented."""
    resume = (
        "Jane Doe\n"
        "Staff Engineer at Acme from 2019 to 2023.\n"
        "Cut deploy time from 40 minutes to 6.\n"
        "Ran the on-call rotation for 12 engineers.\n"
    )
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Staff Engineer", "title_canonical": "Staff Engineer",
            "title_confidence": 0.9,
            "source_evidence": ["Staff Engineer at Acme from 2019 to 2023."],
        }],
        "achievements": [], "education": [], "skills": [],
        "certifications": [], "additional_evidence": [],
    }
    before = resume_pipeline.correlate_extraction_to_cv(resume, extraction)
    assert before["passed"] is False

    after_extraction, after, preserved = resume_pipeline._preserve_uncovered_source(
        resume, extraction, before,
    )

    assert after["passed"] is True
    assert preserved, "the uncovered lines should be preserved"
    # Every preserved line is verbatim resume text, so it grounds itself.
    for line in preserved:
        assert line in resume
    assert after["claims_unsupported"] == 0
    # The role the reading did get is untouched.
    assert len(after_extraction["work_history"]) == 1


def test_a_failure_that_is_not_a_shortfall_still_refuses():
    """An extraction with nothing in it has not fallen short - it failed."""
    resume = "Jane Doe\nStaff Engineer at Acme from 2019 to 2023.\n"
    empty = {
        "contract_version": "resume_extraction.v2",
        "work_history": [], "achievements": [], "education": [],
        "skills": [], "certifications": [], "additional_evidence": [],
    }
    correlation = resume_pipeline.correlate_extraction_to_cv(resume, empty)

    _extraction, after, preserved = resume_pipeline._preserve_uncovered_source(
        resume, empty, correlation,
    )

    assert after["passed"] is False
    assert preserved == []


def test_only_the_sections_that_lost_records_are_re_read():
    """Re-reading is targeted and bounded: not the resume again."""
    assert resume_pipeline._sections_of([
        "$.work_history[2] (start_date)", "$.work_history[3]", "$.skills[0]",
    ]) == ["work_history", "skills"]
    assert resume_pipeline._SECTION_RETRY_LIMIT <= 2


def test_coverage_is_answered_even_when_the_gate_passes():
    """Passing at 0.85 unit coverage used to drop the other 0.15 in silence.

    Salvage ran only on failure, so the ordinary case - a resume good enough to
    accept but not complete - was the one nobody looked at.
    """
    resume = (
        "Jane Doe\nStaff Engineer at Acme from 2019 to 2023.\n"
        "Cut deploy time from 40 minutes to 6.\n"
    )
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Staff Engineer", "title_canonical": "Staff Engineer",
            "title_confidence": 0.9,
            "source_evidence": ["Staff Engineer at Acme from 2019 to 2023."],
        }],
        "achievements": [], "education": [], "skills": [],
        "certifications": [], "additional_evidence": [],
    }
    correlation = resume_pipeline.correlate_extraction_to_cv(resume, extraction)
    # Force the passing case: the guard must not be what decides to look.
    correlation["completeness"]["failure_reasons"] = []
    correlation["passed"] = True

    _ex, _corr, preserved = resume_pipeline._preserve_uncovered_source(
        resume, extraction, correlation,
    )

    assert preserved, "an uncovered line must be kept even on a passing resume"


def test_a_second_reading_that_repeats_itself_adds_nothing():
    """Asked for the uncovered lines, a model may return the whole resume."""
    existing = [{"skill_raw": "COBOL++"}]
    incoming = [{"skill_raw": "COBOL++"}, {"skill_raw": "Fortran"}]

    merged = resume_pipeline._merge_new_records("skills", existing, incoming)

    assert [r["skill_raw"] for r in merged] == ["COBOL++", "Fortran"]


def test_records_are_matched_on_the_fields_the_graph_keys_on():
    """A merge here and a MERGE there must agree about what is a duplicate."""
    same = resume_pipeline._record_identity(
        "work_history", {"title_raw": "Staff Engineer", "employer_raw": "Acme",
                         "start_date": "2019"},
    )
    cased = resume_pipeline._record_identity(
        "work_history", {"title_raw": "staff engineer ", "employer_raw": "ACME",
                         "start_date": "2019"},
    )
    other = resume_pipeline._record_identity(
        "work_history", {"title_raw": "Staff Engineer", "employer_raw": "Globex",
                         "start_date": "2019"},
    )

    assert same == cased
    assert same != other
