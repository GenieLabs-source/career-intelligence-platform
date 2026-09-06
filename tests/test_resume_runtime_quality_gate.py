from __future__ import annotations

import json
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

    assert result["status"] == "error"
    # The reason names the gate that actually rejected. Completeness is scored
    # on what the model produced, not on what survived quarantine, so a dropped
    # claim can no longer be the cause of a coverage failure - and reporting
    # "unsupported claims" when the recheck is clean sent someone hunting a
    # provenance problem that did not exist.
    assert result["reason"] in {
        "unsupported_resume_claims", "incomplete_resume_extraction",
    }
    assert result["validation"]["contract"]["passed"] is True
    correlation = result["validation"]["correlation"]
    assert correlation["enforced"] is True
    # What matters is unchanged: the hallucination was caught, and nothing was
    # written to the graph.
    assert correlation["claims_unsupported"] == 1
    assert correlation["unsupported_claims"][0]["path"] == "$.skills[0]"
    assert any(
        failure["reason"] == "claim_anchor_not_in_source_evidence"
        for failure in correlation["unsupported_claims"][0]["evidence_failures"]
    )
    assert result["diagnostics"]["parsed_extraction"]["skills"][0][
        "skill_raw"
    ] == "Kubernetes"
    assert writes == []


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
