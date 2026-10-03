"""Independent model calls in an ingest run together, and see what they need.

The re-reads of the sections that lost records each asked for one section of
the same resume, yet ran one after the other - a minute or two each on the
production model. And the skill canonicaliser showed the model a taxonomy cut
at 3,000 characters, mid-entry, so twelve of its 101 skills could never match.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ai_gateway import AIResponse
import career_dna_service.ingestion.canonicalizer as canonicalizer
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from career_dna_service.ingestion.taxonomy import SKILL_TAXONOMY

RESUME = """EXPERIENCE
Staff Engineer, Gamma Inc, 2021 - Present
Led migration saving $2M annually.
SKILLS
Python, Kubernetes
"""


@pytest.mark.asyncio
async def test_the_canonicaliser_shows_the_model_the_whole_taxonomy(monkeypatch):
    prompts: list[str] = []

    class Gateway:
        async def generate_json(self, **kwargs):
            prompts.append(kwargs["user"])
            response = AIResponse(text="{}", provider="t", model="t", input_tokens=1, output_tokens=1)
            return {"canonical_id": "", "confidence": 0.0}, response

    monkeypatch.setattr(canonicalizer, "gateway", Gateway())
    monkeypatch.setattr(canonicalizer, "exact_match", lambda value: None)
    monkeypatch.setattr(canonicalizer, "_build_alias_list", lambda: [])

    await canonicalizer.canonicalize("Some Unlisted Skill")

    taxonomy = prompts[0].split("Taxonomy (id: name):\n", 1)[1].split("\n\n", 1)[0]
    shown = json.loads(taxonomy)  # a whole JSON object, not a fragment
    expected = {key for key, value in SKILL_TAXONOMY.items() if isinstance(value, dict)}
    assert set(shown) == expected


@pytest.mark.asyncio
async def test_the_section_re_reads_run_together_and_are_each_kept(monkeypatch):
    in_flight = 0
    overlapped = False

    async def generate(task, user, resume_text):
        nonlocal in_flight, overlapped
        in_flight += 1
        overlapped = overlapped or in_flight > 1
        await asyncio.sleep(0.05)
        in_flight -= 1
        if '"work_history"' in user:
            body = {"work_history": [{
                "title_raw": "Staff Engineer", "title_confidence": 0.9,
                "employer_raw": "Gamma Inc",
                "source_evidence": ["Staff Engineer, Gamma Inc, 2021 - Present"],
            }]}
        else:
            body = {"skills": [
                {"skill_raw": "Python", "source_evidence": ["Python, Kubernetes"]},
                {"skill_raw": "Kubernetes", "source_evidence": ["Python, Kubernetes"]},
            ]}
        return AIResponse(text=json.dumps(body), provider="t", model="t")

    monkeypatch.setattr(resume_pipeline, "_extraction_generate", generate)
    extraction = {
        "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [], "skills": [], "achievements": [], "education": [],
        "certifications": [], "additional_evidence": [],
    }

    merged, _correlation, retried = await resume_pipeline._retry_dropped_sections(
        RESUME, extraction, {"passed": False},
        ["$.work_history[0]", "$.skills[0]"],
    )

    assert overlapped, "the two re-reads should be in flight at the same time"
    assert retried == ["work_history", "skills"]
    assert [role["employer_raw"] for role in merged["work_history"]] == ["Gamma Inc"]
    assert [skill["skill_raw"] for skill in merged["skills"]] == ["Python", "Kubernetes"]


@pytest.mark.asyncio
async def test_one_failed_re_read_does_not_cost_the_other(monkeypatch):
    async def generate(task, user, resume_text):
        if '"work_history"' in user:
            raise RuntimeError("provider blip")
        body = {"skills": [{"skill_raw": "Python", "source_evidence": ["Python, Kubernetes"]}]}
        return AIResponse(text=json.dumps(body), provider="t", model="t")

    monkeypatch.setattr(resume_pipeline, "_extraction_generate", generate)
    extraction = {
        "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [], "skills": [], "achievements": [], "education": [],
        "certifications": [], "additional_evidence": [],
    }

    merged, _correlation, retried = await resume_pipeline._retry_dropped_sections(
        RESUME, extraction, {"passed": False}, ["$.work_history[0]", "$.skills[0]"],
    )

    assert retried == ["skills"]
    assert merged["work_history"] == []
