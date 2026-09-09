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
from fastapi import BackgroundTasks, HTTPException, UploadFile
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


def _capture_job(monkeypatch):
    """The job is where an ingest reports now, so it is where tests read.

    A resume ingest is minutes of work and it used to run inside the upload
    request; CloudFront ends an origin request at sixty seconds, so the browser
    got a 504 while the ingest carried on behind it. The upload is answered
    immediately now and the outcome - including a failure - is written here.
    """
    from career_dna_service import cache

    jobs: list[dict] = []

    async def record(_person_id, data):
        jobs.append(data)
        return True

    monkeypatch.setattr(cache, "set_resume_job", record)
    return jobs


async def _upload_and_drain(monkeypatch, *, person_id="api-person"):
    async def identity_epoch(_person_id):
        return 0

    monkeypatch.setattr("memory.semantic.person_identity_epoch", identity_epoch)
    background = BackgroundTasks()
    upload = UploadFile(
        file=BytesIO(RESUME_TEXT.encode()),
        filename="resume.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    response = await career_main.upload_resume_file(
        background,
        person_id=person_id,
        file=upload,
        upload_order=1,
        identity_epoch=0,
    )
    await background()
    return response


@pytest.mark.parametrize(
    "reason",
    [
        "ai_provider_credentials_rejected",
        "ai_provider_unavailable",
        "llm_provider_not_configured",
        "missing_anthropic_api_key",
        "extraction_parse_failed",
        "unsupported_resume_claims",
        "person_erased",
    ],
)
@pytest.mark.asyncio
async def test_file_upload_reports_ingestion_failures_on_the_job(
    monkeypatch,
    reason,
):
    async def ingest(
        *, person_id, resume_text, upload_order, expected_identity_epoch
    ):
        assert expected_identity_epoch == 0
        return _error_result(reason)

    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    _reject_post_ingestion(monkeypatch)
    jobs = _capture_job(monkeypatch)

    response = await _upload_and_drain(monkeypatch)

    # The file was accepted. Whether it could be read is a separate question
    # and a later answer.
    assert response.status_code == 202

    finished = jobs[-1]
    assert finished["status"] == "error"
    assert finished["reason"] == reason
    assert finished["message"]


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
    async def identity_epoch(_person_id):
        return 0

    async def reserve(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 0
        return 1

    async def ingest(
        *,
        person_id,
        resume_text,
        upload_order,
        expected_identity_epoch,
    ):
        assert expected_identity_epoch == 0
        return _error_result(reason)

    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_identity_epoch",
        identity_epoch,
    )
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
async def test_a_legacy_doc_file_is_refused_as_a_format_not_a_bad_resume(monkeypatch):
    """`detect_format` recognises .doc but no extractor handles it.

    It used to pass the 415 check, reach extraction, and surface as a 422 that
    read like the resume itself was unreadable. It is an unsupported container.
    """
    upload = UploadFile(
        file=BytesIO(b"\xd0\xcf\x11\xe0" + RESUME_TEXT.encode()),
        filename="cv.doc",
        headers=Headers({"content-type": "application/msword"}),
    )

    async def identity_epoch(_person_id):
        return 0

    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        identity_epoch,
    )

    # A format we cannot open is known before any work starts, so it still
    # fails the upload itself. Only what happens after the file is accepted
    # moves to the job.
    with pytest.raises(HTTPException) as failure:
        await career_main.upload_resume_file(
            BackgroundTasks(),
            person_id="api-person",
            file=upload,
            upload_order=1,
            identity_epoch=0,
        )

    assert failure.value.status_code == 415
    assert ".docx" in failure.value.detail
