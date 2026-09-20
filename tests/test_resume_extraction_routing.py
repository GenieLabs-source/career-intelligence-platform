"""Resume extraction can route the sections that need reasoning to a stronger
model. Nothing changes until that model is configured: the resume is read once,
on the extraction model, exactly as before."""

from __future__ import annotations

import json

import pytest

from ai_gateway import AIResponse
import career_dna_service.ingestion.resume_pipeline as resume_pipeline


class _Config:
    def __init__(self, models: dict[str, str]):
        self._models = models

    def model_for(self, task: str) -> str:
        return self._models[task]


class _Gateway:
    def __init__(self, models: dict[str, str], replies: dict[str, dict]):
        self.config = _Config(models)
        self.replies = replies
        self.calls: list[dict] = []

    def is_configured(self):
        return True

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return AIResponse(
            text=json.dumps(self.replies[kwargs["task"]]),
            provider="test",
            model=self.config.model_for(kwargs["task"]),
            input_tokens=100,
            output_tokens=50,
            metadata={"estimated_cost_usd": 0.001, "usage_source": "provider"},
        )


def _one_model():
    return {"extraction": "haiku", "extraction_reasoning": "haiku"}


def _two_models():
    return {"extraction": "haiku", "extraction_reasoning": "sonnet"}


def test_one_model_means_one_pass_over_the_whole_schema(monkeypatch):
    monkeypatch.setattr(resume_pipeline, "gateway", _Gateway(_one_model(), {}))

    assert resume_pipeline._extraction_passes() == (("extraction", None),)
    assert resume_pipeline._task_for_section("skills") == "extraction"


def test_a_gateway_without_a_config_reads_once(monkeypatch):
    class Bare:
        pass

    monkeypatch.setattr(resume_pipeline, "gateway", Bare())

    assert resume_pipeline._extraction_passes() == (("extraction", None),)


def test_a_separate_model_splits_the_read_by_section_group(monkeypatch):
    monkeypatch.setattr(resume_pipeline, "gateway", _Gateway(_two_models(), {}))

    passes = resume_pipeline._extraction_passes()

    # Three groups, balanced by how much each makes the model write: the
    # roles with their achievements, the skills, and the copying sections.
    assert [task for task, _ in passes] == [
        "extraction_reasoning", "extraction_reasoning", "extraction",
    ]
    assert resume_pipeline._task_for_section("work_history") == "extraction_reasoning"
    assert resume_pipeline._task_for_section("skills") == "extraction_reasoning"
    assert resume_pipeline._task_for_section("education") == "extraction"


@pytest.mark.asyncio
async def test_two_passes_merge_into_one_extraction_and_one_usage(monkeypatch):
    gateway = _Gateway(_two_models(), {
        "extraction_reasoning": {
            "contract_version": "resume_extraction.v2",
            "work_history": [{"title_raw": "Engineer"}],
            "skills": [{"skill_raw": "Python"}],
            "education": [{"institution_raw": "should be ignored"}],
        },
        "extraction": {
            "contract_version": "resume_extraction.v2",
            "education": [{"institution_raw": "IIT"}],
            "work_history": [{"title_raw": "should be ignored"}],
        },
    })
    monkeypatch.setattr(resume_pipeline, "gateway", gateway)

    read = await resume_pipeline._read_resume("Engineer at Acme. IIT. Python.")

    # Each pass contributes only the sections it owns.
    assert read.extraction["work_history"] == [{"title_raw": "Engineer"}]
    assert read.extraction["skills"] == [{"skill_raw": "Python"}]
    assert read.extraction["education"] == [{"institution_raw": "IIT"}]
    assert read.extraction["achievements"] == []
    assert read.extraction["contract_version"] == "resume_extraction.v2"
    # The pass prompt names its sections and forbids the rest.
    reasoning_call = next(c for c in gateway.calls if c["task"] == "extraction_reasoning")
    assert '"work_history", "achievements"' in reasoning_call["user"]
    assert "Every other section must be an empty list" in reasoning_call["user"]
    assert all(call["temperature"] == 0.0 for call in gateway.calls)
    # Usage is the sum of all three calls and names both models once each.
    assert read.usage["total_tokens"] == 450
    assert read.usage["model"] == "sonnet + haiku"
    assert read.truncated is False


@pytest.mark.asyncio
async def test_a_cut_off_pass_marks_the_whole_read_truncated(monkeypatch):
    class Truncating(_Gateway):
        async def generate(self, **kwargs):
            if kwargs["task"] == "extraction":
                return AIResponse(
                    text='{"education": [',
                    provider="test",
                    model="haiku",
                    metadata={"stop_reason": "max_tokens"},
                )
            return await super().generate(**kwargs)

    monkeypatch.setattr(resume_pipeline, "gateway", Truncating(_two_models(), {
        "extraction_reasoning": {"contract_version": "resume_extraction.v2"},
    }))

    read = await resume_pipeline._read_resume("resume")

    assert read.extraction is None
    assert read.truncated is True
