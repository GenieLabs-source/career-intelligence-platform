from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager, contextmanager

import pytest

from ai_gateway import AIGateway, EmbeddingGateway
from settings import Settings
from test_support.fake_ai_server import create_server

import career_dna_service.embeddings as embeddings
import career_dna_service.ingestion.discovery_pipeline as discovery
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
import career_dna_service.job_scraper.scraper as scraper
from memory import behavioral, episodic, semantic


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_AI_SERVICE_INTEGRATION") != "1",
    reason="Set RUN_AI_SERVICE_INTEGRATION=1 for local fake-provider service tests",
)


@contextmanager
def _fake_provider_config():
    server = create_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}/v1"
        config = Settings.from_env({
            "AI_PROVIDER": "openai_compatible",
            "AI_BASE_URL": base_url,
            "AI_MODEL_DEFAULT": "fake-default-model",
            "AI_MODEL_EXTRACTION": "fake-extraction-model",
            "AI_MODEL_DISCOVERY": "fake-discovery-model",
            "AI_MODEL_BEHAVIORAL": "fake-behavioral-model",
            "AI_MODEL_JOB_GENERATION": "fake-job-generation-model",
            "AI_INPUT_COST_PER_MILLION": "1",
            "AI_OUTPUT_COST_PER_MILLION": "2",
            "EMBEDDING_PROVIDER": "openai_compatible",
            "EMBEDDING_BASE_URL": base_url,
            "EMBEDDING_MODEL": "fake-embedding-model",
            "EMBEDDING_DIMENSIONS": "3",
            "NEO4J_VECTOR_DIMENSIONS": "3",
        })
        yield config, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_resume_discovery_jobs_and_embeddings_use_real_provider_http(monkeypatch):
    writes: list[tuple[str, dict]] = []

    async def fake_write(query: str, params: dict):
        writes.append((query, params))

    async def fake_write_batch(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def no_existing_snapshot(*args, **kwargs):
        return []

    async def fake_canonicalize(raw_skills: list[str]):
        assert raw_skills == ["Python", "FastAPI"]
        return [("skill:python", 1.0), ("skill:fastapi", 1.0)]

    async def fake_canonical_summary(_person_id: str) -> str:
        return "Senior Backend Engineer with Python and FastAPI experience."

    async def noop(*args, **kwargs):
        return None

    async def fake_discovery_events(_person_id, _session_id, limit=100):
        assert limit == 100
        source_id = "fake-provider-accepted-answer"
        content = {
            "question": "What matters in your next role?",
            "message": (
                "Staff Engineer; 12; Fintech; Remote; impact; technical depth; "
                "unclear ownership; yes; balanced; small_team; mixed; steady; "
                "ic; remote; medium; no; 30; Systems thinking; Led a difficult "
                "platform migration."
            ),
            "turn_index": 1,
            "profile_eligible": False,
            "resume_eligible": False,
        }
        return [
            {
                "id": source_id,
                "turn_type": "discovery_answer",
                "content": content,
                "source": "user",
            },
            {
                "id": "fake-provider-acceptance-marker",
                "turn_type": "discovery_answer_accepted",
                "content": {
                    **content,
                    "source_interaction_id": source_id,
                    "coaching_eligible": True,
                },
                "source": "user",
            },
        ]

    @asynccontextmanager
    async def allow_active_test_person(
        _person_id, *, expected_identity_epoch=None
    ):
        if expected_identity_epoch is not None:
            assert expected_identity_epoch == 0
        yield

    with _fake_provider_config() as (config, provider_server):
        generation_gateway = AIGateway(config)
        monkeypatch.setattr(resume_pipeline, "gateway", generation_gateway)
        monkeypatch.setattr(resume_pipeline, "run_query", no_existing_snapshot)
        monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_write_batch)
        monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize)
        monkeypatch.setattr(semantic, "upsert_many", noop)
        monkeypatch.setattr(semantic, "person_ingestion_guard", allow_active_test_person)
        monkeypatch.setattr(behavioral, "grant_consent", noop)
        monkeypatch.setattr(episodic, "write_event", noop)
        monkeypatch.setattr(episodic, "get_session_events", fake_discovery_events)

        resume_result = await resume_pipeline.ingest_resume(
            "service-integration-person",
            (
                "Currently Senior Backend Engineer at FinGrid, full-time in Remote. "
                "Python and FastAPI. Reduced API latency by 38%. Platform performance."
            ),
        )
        misc_resume_result = await resume_pipeline.ingest_resume(
            "service-integration-misc-person",
            (
                "Currently Senior Backend Engineer, full-time in Remote. Python and "
                "FastAPI. Open-source maintainer of the Latency Lab benchmark suite. "
                "https://example.test/latency-lab"
            ),
        )

        monkeypatch.setattr(discovery, "gateway", generation_gateway)
        monkeypatch.setattr(discovery, "run_write_batch", fake_write_batch)
        monkeypatch.setattr(
            discovery,
            "_load_canonical_summary",
            fake_canonical_summary,
        )
        started = await discovery.start_discovery("service-integration-person")
        session = discovery._sessions[started["session_id"]]
        session["turn_count"] = discovery.MIN_TURNS
        completed = await discovery.complete_discovery(started["session_id"])

        monkeypatch.setattr(scraper, "gateway", generation_gateway)
        jobs = await scraper.ai_generate_jobs(
            ["senior backend engineer remote"],
            {"target_title": "Senior Backend Engineer", "skills": ["Python", "FastAPI"]},
            count=1,
        )

        monkeypatch.setattr(embeddings, "_embedding_gateway", EmbeddingGateway(config))
        monkeypatch.setattr(embeddings, "run_write", fake_write)
        embedded = await embeddings.embed_role("role-1", "Senior Backend Engineer")

    assert resume_result["status"] == "ok"
    assert resume_result["tokens_used"] == 200
    assert resume_result["skills_written"] == 2
    assert misc_resume_result["status"] == "ok"
    assert misc_resume_result["additional_evidence"] == 1
    assert completed["status"] == "completed"
    assert completed["extracted"]["goals"]["target_role"] == "Staff Engineer"
    assert len(jobs) == 1
    assert jobs[0].title == "Senior Backend Platform Engineer"
    assert jobs.tokens_used == 200
    assert jobs.cost_usd == pytest.approx(0.00028)
    assert jobs.model == "fake-job-generation-model"
    assert embedded is True
    assert any("title_embedding" in query for query, _ in writes)
    assert any(
        "AdditionalEvidence" in query
        and params.get("person_id") == "service-integration-misc-person"
        and "Latency Lab" in params.get("text", "")
        for query, params in writes
    )
    requested_models = [request["model"] for request in provider_server.requests]
    assert requested_models.count("fake-extraction-model") >= 3
    assert "fake-discovery-model" in requested_models
    assert "fake-job-generation-model" in requested_models
    assert "fake-embedding-model" in requested_models
