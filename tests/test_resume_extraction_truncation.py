"""A truncated extraction must be reported as truncation, not as bad JSON.

Production incident: a real two-page resume produced exactly 4096 output tokens
— the `max_tokens` ceiling — so the JSON was severed mid-object
(`"employer_confid`). The caller was told `extraction_parse_failed`, which reads
as "the model wrote nonsense" when the truth was "the model was cut off". The
run still cost $0.023, and logged nothing, because spend was only recorded on
the success path.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

import pytest

import career_dna_service.ingestion.resume_pipeline as resume_pipeline
import career_dna_service.main as career_main
from ai_gateway import AIResponse


RESUME_TEXT = (
    "Platform Engineer with extensive experience building reliable APIs, "
    "distributed systems, observability, and data platforms for global teams."
)

# The real production output: a fenced object cut off mid-string.
TRUNCATED_JSON = (
    '```json\n{\n  "contract_version": "resume_extraction.v2",\n'
    '  "work_history": [\n    {\n      "title_raw": "Scrum Master AI Agent",\n'
    '      "employer_confid'
)


@pytest.fixture
def _isolated_graph(monkeypatch):
    async def no_snapshot(*_args, **_kwargs):
        return []

    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        @asynccontextmanager
        async def allow_ingestion(_person_id):
            yield

        monkeypatch.setattr(
            resume_pipeline.semantic_memory,
            "person_ingestion_guard",
            allow_ingestion,
        )


def _gateway_returning(text: str, metadata: dict):
    class StubGateway:
        config = resume_pipeline.gateway.config
        seen: dict = {}

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            StubGateway.seen.update(kwargs)
            return AIResponse(
                text=text,
                provider="openrouter",
                model="anthropic/claude-haiku-4.5",
                input_tokens=2200,
                output_tokens=4096,
                metadata={"estimated_cost_usd": 0.02268, **metadata},
            )

    return StubGateway()


@pytest.mark.asyncio
async def test_a_length_capped_response_is_reported_as_truncation(
    monkeypatch, _isolated_graph
):
    monkeypatch.setattr(
        resume_pipeline,
        "gateway",
        _gateway_returning(TRUNCATED_JSON, {"finish_reason": "length"}),
    )

    result = await resume_pipeline.ingest_resume("trunc-person", RESUME_TEXT)

    assert result["reason"] == "extraction_truncated"
    assert "cut off" in result["message"]
    # The message is read by a candidate in the browser, so it names nothing
    # only an operator can act on.
    assert "RESUME_EXTRACTION_MAX_TOKENS" not in result["message"]
    # By this point the split retry has also been cut off. Retrying an
    # identical resume against the same ceiling repeats the failure and the
    # charge, so this is not a retryable condition.
    assert result["retryable"] is False


@pytest.mark.asyncio
async def test_anthropic_native_max_tokens_is_recognised_too(
    monkeypatch, _isolated_graph
):
    monkeypatch.setattr(
        resume_pipeline,
        "gateway",
        _gateway_returning(TRUNCATED_JSON, {"stop_reason": "max_tokens"}),
    )

    result = await resume_pipeline.ingest_resume("trunc-person", RESUME_TEXT)

    assert result["reason"] == "extraction_truncated"


@pytest.mark.asyncio
async def test_genuinely_malformed_json_is_still_a_parse_failure(
    monkeypatch, _isolated_graph
):
    """The distinction has to survive: a complete-but-wrong answer is different."""
    monkeypatch.setattr(
        resume_pipeline,
        "gateway",
        _gateway_returning("not json at all", {"finish_reason": "stop"}),
    )

    result = await resume_pipeline.ingest_resume("garbage-person", RESUME_TEXT)

    assert result["reason"] == "extraction_parse_failed"
    assert result["retryable"] is True


@pytest.mark.asyncio
async def test_extraction_asks_for_more_than_the_ceiling_that_broke_production(
    monkeypatch, _isolated_graph
):
    stub = _gateway_returning("not json", {"finish_reason": "stop"})
    monkeypatch.setattr(resume_pipeline, "gateway", stub)

    await resume_pipeline.ingest_resume("budget-person", RESUME_TEXT)

    assert type(stub).seen["max_tokens"] > 4096


def test_the_output_ceiling_scales_with_the_document(monkeypatch):
    """A fixed ceiling was wrong twice for the same reason.

    4096 severed two-page resumes; 16000 severed a five-thousand-character one
    as soon as its entries stopped being dropped. Real extractions run 1.7 to
    2.3 output tokens per input character, so the room is bought per character
    - and none of it is spent unless the model writes it.
    """
    monkeypatch.delenv("RESUME_EXTRACTION_MAX_TOKENS", raising=False)
    tokens = resume_pipeline._resume_extraction_max_tokens

    # The resume that truncated at 16000 now gets room to finish.
    assert tokens("x" * 5239) > 16000
    # A long CV gets proportionally more, and a short one is not starved.
    assert tokens("x" * 15000) > tokens("x" * 5239)
    assert tokens("x" * 200) >= 8000
    # The cap is the runaway guard, not a quality setting, so it sits well
    # clear of any real document - and no higher than a model will accept:
    # above 64000 the provider answers 400 before generating, and that read
    # as "temporarily unavailable" for every resume over ~16,000 characters.
    assert tokens("x" * 500000) == 64000
    # No text - a rebuild that has not read the file yet - keeps a usable default.
    assert tokens("") == 32000


def test_the_output_ceiling_is_configurable_and_bounded(monkeypatch):
    monkeypatch.delenv("RESUME_EXTRACTION_MAX_TOKENS", raising=False)
    assert resume_pipeline._resume_extraction_max_tokens() == 32000

    monkeypatch.setenv("RESUME_EXTRACTION_MAX_TOKENS", "24000")
    assert resume_pipeline._resume_extraction_max_tokens() == 24000

    # Never below the ceiling that is already known to truncate real resumes,
    # and never so high that one runaway response can bill without limit.
    monkeypatch.setenv("RESUME_EXTRACTION_MAX_TOKENS", "10")
    assert resume_pipeline._resume_extraction_max_tokens() == 4096
    monkeypatch.setenv("RESUME_EXTRACTION_MAX_TOKENS", "999999")
    assert resume_pipeline._resume_extraction_max_tokens() == 64000
    monkeypatch.setenv("RESUME_EXTRACTION_MAX_TOKENS", "not-a-number")
    assert resume_pipeline._resume_extraction_max_tokens() == 32000


def test_truncation_is_a_content_failure_not_a_provider_outage():
    """It must map to 422, not the 503 reserved for provider unavailability."""
    assert "extraction_truncated" not in resume_pipeline.AI_PROVIDER_ERROR_REASONS


def test_a_failed_ingest_records_what_it_spent(caplog):
    import logging

    from fastapi import HTTPException

    result = {
        "status": "error",
        "reason": "extraction_truncated",
        "message": "cut off",
        "ai_usage": {
            "total": {
                "input_tokens": 2200,
                "output_tokens": 4096,
                "estimated_cost_usd": 0.02268,
                "cost_complete": True,
            },
            "canonicalization": {"calls": 0},
        },
    }

    with caplog.at_level(logging.INFO, logger="career_dna_service.main"):
        with pytest.raises(HTTPException) as failure:
            career_main._raise_for_resume_ingest_error(result)

    assert failure.value.status_code == 422
    line = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("resume_ingest_spend")
    )
    assert "source=failed" in line
    assert "cost_usd=0.022680" in line


@pytest.mark.asyncio
async def test_a_truncated_whole_schema_read_is_retried_one_group_at_a_time(
    monkeypatch,
):
    """The schema is what did not fit, so ask for it in parts before refusing.

    The v2 contract quotes the resume back inside every record, so the JSON is
    a multiple of the document and one cut-off object voids the whole answer.
    Splitting the read gives each answer the same ceiling for a fraction of
    the schema.
    """
    calls: list[dict] = []
    replies = {
        "work_history": [{"title_raw": "Platform Engineer"}],
        "education": [{"institution_raw": "IIT"}],
    }

    class Splitting:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return AIResponse(
                    text=TRUNCATED_JSON,
                    provider="openrouter",
                    model="anthropic/claude-sonnet-5",
                    input_tokens=4145,
                    output_tokens=22044,
                    metadata={
                        "finish_reason": "length",
                        "estimated_cost_usd": 0.2287,
                    },
                )
            body = {"contract_version": "resume_extraction.v2"}
            body.update({
                section: records
                for section, records in replies.items()
                if f'"{section}"' in kwargs["user"]
            })
            return AIResponse(
                text=json.dumps(body),
                provider="openrouter",
                model="anthropic/claude-sonnet-5",
                input_tokens=4145,
                output_tokens=5000,
                metadata={"finish_reason": "stop", "estimated_cost_usd": 0.05},
            )

    monkeypatch.setattr(resume_pipeline, "gateway", Splitting())

    read = await resume_pipeline._read_resume(RESUME_TEXT)

    # One whole-schema pass, then one call per section group. The groups
    # went from two to three when the read was balanced by output size.
    assert len(calls) == 4
    assert calls[0]["user"].count("Return only the") == 0
    assert read.truncated is False
    assert read.extraction["work_history"] == replies["work_history"]
    assert read.extraction["education"] == replies["education"]
    # The cut-off reading was billed too, so it stays in the usage record.
    assert read.usage["estimated_cost_usd"] == pytest.approx(0.2287 + 0.05 * 3)
    assert read.usage["output_tokens"] == 22044 + 5000 * 3


@pytest.mark.asyncio
async def test_extraction_tells_the_model_not_to_spend_the_budget_thinking(
    monkeypatch, _isolated_graph
):
    """Thinking is billed as output and drawn from the same ceiling as the JSON.

    Production moved extraction onto a model that thinks by default, and a
    5,511-character resume came back at exactly the computed ceiling with the
    JSON severed. Transcription does not need reasoning, so it asks for none.
    """
    stub = _gateway_returning("not json", {"finish_reason": "stop"})
    monkeypatch.setattr(resume_pipeline, "gateway", stub)

    await resume_pipeline.ingest_resume("no-thinking-person", RESUME_TEXT)

    assert type(stub).seen["reasoning"] is False
    assert type(stub).seen["temperature"] == 0.0


@pytest.mark.asyncio
async def test_a_cut_off_section_group_is_re_read_one_section_at_a_time(monkeypatch):
    """The parallel read had no answer for truncation at all.

    Production reads the three section groups at once. When one of them ran
    out of room the upload failed as extraction_truncated - "try a shorter
    resume" - although the other two groups had finished. Now only the group
    that was cut off is read again, one section per call.
    """
    calls: list[dict] = []
    replies = {
        "work_history": [{"title_raw": "Platform Engineer"}],
        "achievements": [{"description": "Cut costs by 30%"}],
        "skills": [{"skill_raw": "Python"}],
        "education": [{"institution_raw": "IIT"}],
    }

    class Parallel:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            calls.append(kwargs)
            user = kwargs["user"]
            if '"work_history", "achievements"' in user:
                return AIResponse(
                    text=TRUNCATED_JSON, provider="openrouter", model="sonnet",
                    input_tokens=100, output_tokens=64000,
                    metadata={"finish_reason": "length", "estimated_cost_usd": 1.0},
                )
            body = {"contract_version": "resume_extraction.v2"}
            body.update({
                section: records for section, records in replies.items()
                if f'"{section}"' in user
            })
            return AIResponse(
                text=json.dumps(body), provider="openrouter", model="sonnet",
                input_tokens=100, output_tokens=10,
                metadata={"finish_reason": "stop", "estimated_cost_usd": 0.01},
            )

    monkeypatch.setenv("RESUME_EXTRACTION_PARALLEL", "true")
    monkeypatch.setattr(resume_pipeline, "gateway", Parallel())

    read = await resume_pipeline._read_resume(RESUME_TEXT)

    # Three group reads, then the cut-off group as its two sections.
    assert len(calls) == 5
    assert read.truncated is False
    for section, records in replies.items():
        assert read.extraction[section] == records
    # The cut-off read was billed too.
    assert read.usage["estimated_cost_usd"] == pytest.approx(1.0 + 0.01 * 4)
    assert read.usage["output_tokens"] == 64000 + 10 * 4
