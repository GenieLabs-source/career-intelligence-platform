"""An upload that can succeed is never reported as one that cannot.

Each guard here pins a way an upload used to fail, or stay failed, for a
reason the person could not act on: a permanent provider rejection dressed as
a blip, a one-draw gate failure cached as final for an hour, a memory event
that conflicts with itself after the formula behind it changes, a thinking
model spending a transcription budget on thought, and a graph transaction
given one retry against a deadlock.
"""

from __future__ import annotations

import pytest

from ai_gateway import ProviderResponseError
from career_dna_service.graph import neo4j_client
from career_dna_service.ingestion import (
    canonicalizer,
    discovery_pipeline,
    resume_pipeline,
)
from memory import episodic, semantic


# -- A provider that refuses the request is not "temporarily unavailable" ------


def test_a_provider_400_is_a_rejection_the_person_is_told_about():
    result = resume_pipeline._provider_failure_response(
        ProviderResponseError("bad request", status_code=400, retryable=False)
    )
    assert result["reason"] == "ai_provider_rejected_request"
    assert result["retryable"] is False
    assert "not changed" in result["message"]
    assert result["provider_status_code"] == 400


@pytest.mark.parametrize("status_code", [500, 502, 503, 529, None])
def test_an_outage_stays_a_retryable_outage(status_code):
    result = resume_pipeline._provider_failure_response(
        ProviderResponseError("down", status_code=status_code, retryable=True)
    )
    assert result["reason"] == "ai_provider_unavailable"
    assert result["retryable"] is True


@pytest.mark.parametrize("status_code", [401, 402, 403])
def test_a_credential_or_balance_problem_is_still_named_as_such(status_code):
    result = resume_pipeline._provider_failure_response(
        ProviderResponseError("no", status_code=status_code, retryable=False)
    )
    assert result["reason"] == "ai_provider_credentials_rejected"


@pytest.mark.parametrize("status_code", [408, 429])
def test_a_timeout_or_rate_limit_is_not_a_rejection(status_code):
    result = resume_pipeline._provider_failure_response(
        ProviderResponseError("wait", status_code=status_code, retryable=True)
    )
    assert result["reason"] == "ai_provider_unavailable"


# -- The output ceiling is one a model can honour --------------------------------


def test_the_extraction_ceiling_is_within_a_model_output_limit():
    """Above 64k the provider answers 400 before generating, and that read as
    "temporarily unavailable" for every resume over ~16,000 characters."""
    assert resume_pipeline._RESUME_EXTRACTION_CAP == 64000
    assert resume_pipeline._resume_extraction_max_tokens("x" * 100_000) == 64000


# -- The memory event tolerates its own recomputation -----------------------------


@pytest.mark.asyncio
async def test_a_recorded_resume_event_with_new_content_is_not_a_failure(monkeypatch):
    """experience_years is derived, and its formula changed (9f6b890). A
    rebuild or a replay of the same file reaches the episodic write with a
    different payload under the same idempotency key; the conflict used to
    make every such run a permanent "partial"."""
    written = []

    async def upsert_many(person_id, facts, **kwargs):
        written.append((person_id, facts, kwargs))

    async def write_event(**kwargs):
        raise episodic.IdempotencyConflictError(
            "idempotency_key was already used for different input"
        )

    monkeypatch.setattr(semantic, "upsert_many", upsert_many)
    monkeypatch.setattr(episodic, "write_event", write_event)

    await resume_pipeline._sync_resume_memory(
        "person-1",
        {
            "work_history": [
                {"title_raw": "Principal Engineer", "employer_raw": "Acme",
                 "start_date": "2020-01", "end_date": "present", "is_current": True},
            ],
            "skills": [{"skill_raw": "Python"}],
        },
        resume_event_id="fingerprint-1",
    )

    # The facts were replaced by source regardless.
    assert written and written[0][2]["replace_source"] is True
    keys = {fact["fact_key"] for fact in written[0][1]}
    assert {"current_title", "experience_years", "resume_ingested", "python"} <= keys


@pytest.mark.asyncio
async def test_any_other_memory_failure_still_propagates(monkeypatch):
    async def upsert_many(person_id, facts, **kwargs):
        return None

    async def write_event(**kwargs):
        raise RuntimeError("postgres away")

    monkeypatch.setattr(semantic, "upsert_many", upsert_many)
    monkeypatch.setattr(episodic, "write_event", write_event)

    with pytest.raises(RuntimeError):
        await resume_pipeline._sync_resume_memory(
            "person-1", {"work_history": [], "skills": []}, resume_event_id="f",
        )


# -- Transcription calls do not think ---------------------------------------------


def _call_text(module, marker: str, span: int = 900) -> str:
    text = open(module.__file__, encoding="utf-8").read()
    start = text.index(marker)
    return text[start:start + span]


def test_discovery_completion_extraction_leaves_reasoning_off():
    """Same failure class as the resume read (70889ee): a thinking model drew
    its thinking from a 2-16k budget and cut the JSON off, and the completion
    failed as extraction_parse_failed on every attempt."""
    call = _call_text(discovery_pipeline, "extraction_response = await gateway.generate(")
    assert "reasoning=False" in call


def test_skill_canonicalization_leaves_reasoning_off():
    call = _call_text(canonicalizer, "parsed, response = await gateway.generate_json(")
    assert "reasoning=False" in call
    assert "max_tokens=150" in call


# -- The graph transaction can outlive a deadlock ---------------------------------


def test_the_graph_transaction_retry_budget_covers_a_deadlock():
    """Two uploads sharing a Skill node deadlock; Neo4j aborts one with a
    TransientError the driver retries with ~1s back-off. 2s bought one retry
    while the other batch was still running, and the paid extraction was lost
    with the write."""
    text = open(neo4j_client.__file__, encoding="utf-8").read()
    driver = text[text.index("AsyncGraphDatabase.driver("):]
    driver = driver[:driver.index(")\n")]
    assert "max_transaction_retry_time=15" in driver
    # Fast failure for readiness is a separate knob and stays fast.
    assert "connection_timeout=3" in driver


# -- A gate failure is one model draw, and the next draw may pass ----------------


def test_a_quality_gate_failure_can_be_retried():
    """The job cache replays a terminal error to every "Retry upload" for an
    hour unless it is marked retryable. The history shows the same resume
    passing the gate on the next attempt (8c38410, 2454273), so a gate
    failure must not be cached as final."""
    usage = {
        "input_tokens": 1200, "output_tokens": 800, "total_tokens": 2000,
        "estimated_cost_usd": 0.01, "provider": "test", "model": "test-model",
    }
    result = resume_pipeline._quality_failure_response(
        reason="incomplete_resume_extraction",
        message="Resume extraction omitted a material portion of the submitted resume.",
        person_id="person-1",
        resume_text="resume",
        resume_fingerprint="fp",
        raw_extraction="{}",
        extraction={"work_history": []},
        extraction_usage=usage,
        validation={"valid": False},
    )
    assert result["status"] == "error"
    assert result["retryable"] is True
    assert result["graph_status"] == "not_written"
