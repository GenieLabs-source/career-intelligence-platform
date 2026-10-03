"""The provenance gate never holds the event loop.

The gate is pure CPU - thousands of excerpt searches per pass - and it ran on
the event loop. On a 0.25 vCPU task a long resume held the loop for seconds at
a time, so every other request on the task waited: status polls, the lease
heartbeat that keeps the upload's claim alive, and /health.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

import pytest

from ai_gateway import AIResponse
import career_dna_service.ingestion.resume_pipeline as resume_pipeline

RESUME = "EXPERIENCE\nStaff Engineer, Gamma Inc, 2021 - Present\nLed migration saving $2M annually.\n"
EXTRACTION = {
    "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
    "work_history": [{
        "title_raw": "Staff Engineer",
        "title_confidence": 0.9,
        "employer_raw": "Gamma Inc",
        "source_evidence": ["Staff Engineer, Gamma Inc, 2021 - Present"],
    }],
    "achievements": [{
        "description": "Led migration saving $2M annually.",
        "metric_type": "qualitative",
        "in_role_sequence": 1,
        "source_evidence": ["Led migration saving $2M annually."],
    }],
    "education": [], "skills": [], "certifications": [], "additional_evidence": [],
}


@pytest.mark.asyncio
async def test_the_loop_keeps_answering_while_the_gate_runs(monkeypatch):
    class Gateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            return AIResponse(
                text=json.dumps(EXTRACTION), provider="t", model="t",
                input_tokens=1, output_tokens=1, metadata={"estimated_cost_usd": 0.0},
            )

    real_correlate = resume_pipeline.correlate_extraction_to_cv
    blocked_seconds = 0.0

    def slow_correlate(*args, **kwargs):
        # Stands in for a long resume on a slow CPU: blocking work.
        nonlocal blocked_seconds
        started = time.perf_counter()
        time.sleep(0.15)
        blocked_seconds += time.perf_counter() - started
        return real_correlate(*args, **kwargs)

    async def no_snapshot(*_args, **_kwargs):
        return []

    @asynccontextmanager
    async def allow(_person_id, **_kwargs):
        yield 0

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", Gateway())
    monkeypatch.setattr(resume_pipeline, "correlate_extraction_to_cv", slow_correlate)
    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    monkeypatch.setattr(resume_pipeline.semantic_memory, "person_ingestion_guard", allow)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", noop)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", noop)

    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.01)
            ticks += 1

    ticking = asyncio.create_task(ticker())
    try:
        result = await resume_pipeline.ingest_resume("loop-person", RESUME)
    finally:
        done.set()
        await ticking

    assert result["status"] == "ok"
    assert blocked_seconds >= 0.15
    # Had the gate run on the loop, the ticker could not have run while it
    # blocked. Half the blocked time in ticks is a loose floor for CI noise.
    assert ticks >= int(blocked_seconds / 0.01 / 2)
