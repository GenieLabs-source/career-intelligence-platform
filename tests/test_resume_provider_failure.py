"""Resume ingestion must survive an AI provider failure.

Production regression: OpenRouter answered the extraction call with HTTP 402
(exhausted balance). The normalized ``ProviderResponseError`` escaped
``ingest_resume`` and the resume upload returned a bare 500 with a stack trace,
so the resume page could only say "Resume upload failed (500)". A provider
outage is a dependency failure, not a bad upload, and it has to reach the page
as a 503 carrying a message the user can act on.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

import career_dna_service.main as career_main
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from ai_gateway import ProviderConfigurationError, ProviderResponseError
from career_dna_service import cache


RESUME_TEXT = (
    "Platform Engineer with extensive experience building reliable APIs, "
    "distributed systems, observability, and data platforms for global teams."
)


@pytest.fixture
def _isolated_graph(monkeypatch):
    """Keep the pipeline off Neo4j so only the provider call can fail."""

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


def _failing_gateway(error: Exception):
    class FailingGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            raise error

    return FailingGateway()


@pytest.mark.asyncio
async def test_exhausted_provider_balance_is_a_structured_error(monkeypatch, _isolated_graph):
    monkeypatch.setattr(
        resume_pipeline,
        "gateway",
        _failing_gateway(
            ProviderResponseError(
                "AI provider request failed with HTTP 402",
                status_code=402,
                retryable=False,
            )
        ),
    )

    result = await resume_pipeline.ingest_resume("billing-person", RESUME_TEXT)

    assert result["status"] == "error"
    assert result["reason"] == "ai_provider_credentials_rejected"
    assert result["retryable"] is False
    assert result["provider_status_code"] == 402
    assert "not changed" in result["message"]


@pytest.mark.asyncio
async def test_provider_outage_is_reported_as_retryable(monkeypatch, _isolated_graph):
    monkeypatch.setattr(
        resume_pipeline,
        "gateway",
        _failing_gateway(
            ProviderResponseError(
                "AI provider request timed out",
                retryable=True,
            )
        ),
    )

    result = await resume_pipeline.ingest_resume("outage-person", RESUME_TEXT)

    assert result["status"] == "error"
    assert result["reason"] == "ai_provider_unavailable"
    assert result["retryable"] is True
    assert result["provider_status_code"] is None


@pytest.mark.asyncio
async def test_unconfigured_provider_is_reported_without_leaking_internals(
    monkeypatch,
    _isolated_graph,
):
    monkeypatch.setattr(
        resume_pipeline,
        "gateway",
        _failing_gateway(
            ProviderConfigurationError("The selected AI provider is not configured")
        ),
    )

    result = await resume_pipeline.ingest_resume("unconfigured-person", RESUME_TEXT)

    assert result["status"] == "error"
    assert result["reason"] == "llm_provider_not_configured"
    assert result["retryable"] is False


def _error_result(reason: str) -> dict:
    return {
        "status": "error",
        "reason": reason,
        "message": "Resume analysis is unavailable right now.",
        "retryable": reason == "ai_provider_unavailable",
    }


def _reject_post_ingestion(monkeypatch):
    async def unexpected(*_args, **_kwargs):
        raise AssertionError("failed ingestion must skip post-ingestion work")

    monkeypatch.setattr(cache, "invalidate_person", unexpected)
    monkeypatch.setattr(career_main, "_generate_embeddings", unexpected)


@pytest.mark.parametrize(
    ("reason", "expected_status"),
    [
        ("ai_provider_credentials_rejected", 503),
        ("ai_provider_unavailable", 503),
        ("llm_provider_not_configured", 503),
        ("missing_anthropic_api_key", 503),
        ("extraction_parse_failed", 422),
        ("unsupported_resume_claims", 422),
        ("person_erased", 410),
    ],
)
@pytest.mark.asyncio
async def test_file_upload_maps_ingestion_failures_to_the_right_status(
    monkeypatch,
    reason,
    expected_status,
):
    async def ingest(*, person_id, resume_text, upload_order):
        return _error_result(reason)

    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    _reject_post_ingestion(monkeypatch)

    upload = UploadFile(
        file=BytesIO(RESUME_TEXT.encode()),
        filename="resume.txt",
        headers=Headers({"content-type": "text/plain"}),
    )

    with pytest.raises(HTTPException) as failure:
        await career_main.upload_resume_file(
            person_id="api-person",
            file=upload,
            upload_order=1,
        )

    assert failure.value.status_code == expected_status
    assert failure.value.detail["reason"] == reason
    assert failure.value.detail["message"]


@pytest.mark.parametrize(
    ("reason", "expected_status"),
    [
        ("ai_provider_credentials_rejected", 503),
        ("extraction_parse_failed", 422),
        ("person_erased", 410),
    ],
)
@pytest.mark.asyncio
async def test_text_ingest_maps_ingestion_failures_to_the_right_status(
    monkeypatch,
    reason,
    expected_status,
):
    async def reserve(_person_id):
        return 1

    async def ingest(*, person_id, resume_text, upload_order):
        return _error_result(reason)

    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    _reject_post_ingestion(monkeypatch)

    with pytest.raises(HTTPException) as failure:
        await career_main.ingest_resume_endpoint(
            career_main.ResumeIngestRequest(
                person_id="api-person",
                resume_text=RESUME_TEXT,
            )
        )

    assert failure.value.status_code == expected_status
    assert failure.value.detail["reason"] == reason


@pytest.mark.asyncio
async def test_a_legacy_doc_file_is_refused_as_a_format_not_a_bad_resume():
    """`detect_format` recognises .doc but no extractor handles it.

    It used to pass the 415 check, reach extraction, and surface as a 422 that
    read like the resume itself was unreadable. It is an unsupported container.
    """
    upload = UploadFile(
        file=BytesIO(b"\xd0\xcf\x11\xe0" + RESUME_TEXT.encode()),
        filename="cv.doc",
        headers=Headers({"content-type": "application/msword"}),
    )

    with pytest.raises(HTTPException) as failure:
        await career_main.upload_resume_file(
            person_id="api-person", file=upload, upload_order=1
        )

    assert failure.value.status_code == 415
    assert ".docx" in failure.value.detail
