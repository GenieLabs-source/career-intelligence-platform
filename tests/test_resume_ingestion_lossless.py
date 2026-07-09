from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from memory import behavioral, episodic, semantic


@pytest.mark.asyncio
async def test_resume_ingestion_preserves_unmapped_and_low_confidence_evidence(monkeypatch):
    extraction = {
        "work_history": [
            {
                "title_raw": "Backend Fellow",
                "title_canonical": "Backend Engineer",
                "title_confidence": 0.92,
                "employer_raw": "FinGrid",
                "employer_canonical": "FinGrid",
                "employer_confidence": 0.95,
                "start_date": "2021",
                "end_date": "present",
                "is_current": True,
                "employment_type": "full_time",
                "description": "Built APIs.",
            },
            {
                "title_raw": "Ambiguous Builder",
                "title_confidence": 0.31,
                "description": "Side project work that does not map cleanly.",
            },
        ],
        "education": [],
        "skills": [
            {
                "skill_raw": "COBOL++",
                "canonical_confidence": 0.44,
                "proficiency_inferred": 0.6,
                "proficiency_confidence": 0.6,
                "years_mentioned": None,
                "context_snippets": ["Built a legacy-adjacent parser in COBOL++."],
            }
        ],
        "achievements": [
            {
                "description": "Reduced batch processing time by 12 hours.",
                "metric_type": "time",
                "metric_value": 12,
                "metric_unit": "hours",
                "context": "Claim belonged to skipped ambiguous role.",
                "in_role_sequence": 2,
            }
        ],
        "certifications": [],
        "portfolio_projects": [
            {
                "name": "Latency Lab",
                "detail": "Open-source benchmark project not represented by canonical fields.",
            }
        ],
    }

    class FakeMessages:
        async def create(self, **kwargs):
            return SimpleNamespace(
                content=[SimpleNamespace(text=json.dumps(extraction))],
                usage=SimpleNamespace(input_tokens=10, output_tokens=20),
            )

    class FakeClient:
        messages = FakeMessages()

    writes: list[tuple[str, dict]] = []

    async def fake_run_write(query: str, params: dict):
        writes.append((query, params))

    async def fake_canonicalize_batch(raw_skills: list[str]):
        assert raw_skills == ["COBOL++"]
        return [(None, 0.42)]

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(resume_pipeline, "_client", FakeClient())
    monkeypatch.setattr(resume_pipeline, "run_write", fake_run_write)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    result = await resume_pipeline.ingest_resume(
        "lossless-person",
        "Senior Backend Engineer at FinGrid. Built APIs. Skills include COBOL++.",
    )

    assert result["status"] == "ok"
    assert result["skipped"] == 1
    assert result["review_queue_size"] == 2
    assert result["additional_evidence"] == 4

    evidence_params = [
        params for query, params in writes
        if "AdditionalEvidence" in query
    ]
    reasons = {params["reason"] for params in evidence_params}
    data = [json.loads(params["data_json"]) for params in evidence_params]

    assert reasons == {
        "field_not_in_canonical_model:portfolio_projects",
        "achievement_without_written_role",
        "low_title_confidence",
        "low_canonical_confidence",
    }
    assert any(item.get("skill_raw") == "COBOL++" for item in data)
    assert any(item.get("title_raw") == "Ambiguous Builder" for item in data)
    assert any("portfolio_projects" in item for item in data)
    assert any(item.get("description") == "Reduced batch processing time by 12 hours." for item in data)
