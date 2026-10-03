"""An accepted upload always ends: done, or an error the page can show.

Nothing bounded an ingest. A provider connection held open by keep-alives, or
a stalled graph write, left the job "processing" while its own heartbeat
renewed the lease - past the fifteen minutes the page waits, and past every
retry, which re-attached to the live claim. The worker now gives the ingest a
deadline inside the page's patience and records a retryable error at it.
"""

from __future__ import annotations

import asyncio

import pytest

import career_dna_service.main as career_main
from ai_gateway import AIResponse, ProviderResponseError
from career_dna_service import cache
from career_dna_service.ingestion import resume_jobs, resume_pipeline
from tests.test_resume_upload_reliability import CLAIM_ID, RESUME_TEXT


def test_the_deadline_ends_inside_the_pages_patience():
    page_wait_seconds = 900  # awaitResumeIngest's default timeoutMs / 1000
    slowest_poll_seconds = 6  # its maxDelayMs
    assert (
        career_main._RESUME_INGEST_DEADLINE_SECONDS + 2 * slowest_poll_seconds
        < page_wait_seconds
    )


@pytest.mark.asyncio
async def test_a_stuck_ingest_ends_with_a_retryable_error(monkeypatch):
    recorded: list[dict] = []
    cleaned: list[tuple[str, str]] = []
    stopped = asyncio.Event()

    async def renew(_person_id, **_claim):
        return True

    async def hang(**_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def record(_person_id, data):
        recorded.append(data)
        return True

    async def complete(job_id, claim_id):
        cleaned.append((job_id, claim_id))
        return True

    monkeypatch.setattr(cache, "renew_resume_job_lease", renew)
    monkeypatch.setattr(cache, "set_resume_job", record)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete)
    monkeypatch.setattr(career_main, "ingest_resume", hang)
    monkeypatch.setattr(career_main, "_RESUME_INGEST_DEADLINE_SECONDS", 0.05)

    await asyncio.wait_for(
        career_main._process_resume_upload(
            person_id="person-1",
            resume_text=RESUME_TEXT,
            upload_order=7,
            identity_epoch=3,
            filename="resume.pdf",
            fmt="pdf",
            attempt=1,
            claim_id=CLAIM_ID,
            durable_job_id="durable-job-1",
            durable_claim_id=CLAIM_ID,
        ),
        timeout=5,
    )

    assert stopped.is_set(), "the stuck ingest itself must be cancelled"
    assert len(recorded) == 1
    job = recorded[0]
    assert job["status"] == "error"
    assert job["reason"] == "resume_processing_timed_out"
    assert job["retryable"] is True
    assert job["claim_id"] == CLAIM_ID
    assert "upload it again" in job["message"]
    # The private queued text is deleted once the terminal state is written.
    assert cleaned == [("durable-job-1", CLAIM_ID)]


@pytest.mark.asyncio
async def test_a_failed_extraction_pass_stops_the_passes_still_running(monkeypatch):
    cancelled: list[str] = []

    class Gateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, *, task, user, **_kwargs):
            if "work_history" in user:
                await asyncio.sleep(0)
                raise ProviderResponseError("HTTP 503", status_code=503, retryable=True)
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(task)
                raise
            return AIResponse(text="{}", provider="t", model="t")

    monkeypatch.setattr(resume_pipeline, "gateway", Gateway())

    with pytest.raises(ProviderResponseError):
        await asyncio.wait_for(
            resume_pipeline._run_extraction_passes(
                resume_pipeline._EXTRACTION_GROUPS, "Resume text",
            ),
            timeout=5,
        )

    assert sorted(cancelled) == ["extraction", "extraction_reasoning"]
