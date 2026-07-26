from __future__ import annotations

import os
import uuid

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from career_dna_service.job_scraper import api, storage
from memory import episodic


@pytest.fixture
def app(monkeypatch):
    calls: list[dict] = []

    async def fake_init_tables():
        return None

    async def fake_get_jobs(**kwargs):
        calls.append(kwargs)
        return [{"person_id": kwargs["person_id"]}]

    async def fake_authorize(_request, _person_id):
        return None

    async def fake_active(_person_id):
        return None

    monkeypatch.setattr(api, "init_tables", fake_init_tables)
    monkeypatch.setattr(api, "get_jobs", fake_get_jobs)
    monkeypatch.setattr(api, "authorize_person", fake_authorize)
    monkeypatch.setattr(api, "ensure_person_not_erased", fake_active)
    application = FastAPI()
    application.include_router(api.router)
    application.state.get_job_calls = calls
    return application


@pytest.mark.asyncio
async def test_discovered_jobs_requires_person_scope(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        missing = await client.get("/jobs/discovered")
        blank = await client.get("/jobs/discovered", params={"person_id": "   "})

    assert missing.status_code == 422
    assert blank.status_code == 422
    assert app.state.get_job_calls == []


@pytest.mark.asyncio
async def test_discovered_jobs_always_filters_by_requested_person(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/jobs/discovered",
            params={"person_id": "candidate-123", "min_score": 42},
        )

    assert response.status_code == 200
    assert response.json() == {
        "jobs": [{"person_id": "candidate-123"}],
        "count": 1,
    }
    assert app.state.get_job_calls == [
        {
            "person_id": "candidate-123",
            "min_score": 42,
            "source": None,
            "quality": None,
            "limit": 50,
            "offset": 0,
        }
    ]


@pytest.mark.asyncio
async def test_discovered_jobs_closes_post_read_erasure_race(app, monkeypatch):
    async def erased(_person_id):
        raise HTTPException(status_code=410, detail="identity erased")

    monkeypatch.setattr(api, "ensure_person_not_erased", erased)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/jobs/discovered",
            params={"person_id": "candidate-erased"},
        )

    assert app.state.get_job_calls[-1]["person_id"] == "candidate-erased"
    assert response.status_code == 410
    assert response.json() == {"detail": "identity erased"}


@pytest.mark.asyncio
async def test_job_interactions_close_post_read_erasure_race(app, monkeypatch):
    reads = []

    async def get_interactions(person_id):
        reads.append(person_id)
        return {"saved": ["private-job"]}

    async def erased(_person_id):
        raise HTTPException(status_code=410, detail="identity erased")

    monkeypatch.setattr(episodic, "get_job_interactions", get_interactions)
    monkeypatch.setattr(api, "ensure_person_not_erased", erased)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get("/jobs/interactions/candidate-erased")

    assert reads == ["candidate-erased"]
    assert response.status_code == 410
    assert response.json() == {"detail": "identity erased"}


@pytest.mark.asyncio
async def test_storage_rejects_blank_person_before_database_access(monkeypatch):
    async def fail_if_called():
        raise AssertionError("database pool must not be opened for an unscoped query")

    monkeypatch.setattr(storage, "get_pool", fail_if_called)

    with pytest.raises(ValueError, match="person_id must not be blank"):
        await storage.get_jobs(person_id="  ")


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="Set RUN_POSTGRES_INTEGRATION=1 with local Postgres running",
)
async def test_live_postgres_job_scope_and_evidence_coverage(monkeypatch):
    person_id = f"job-privacy-{uuid.uuid4()}"
    other_person_id = f"job-privacy-{uuid.uuid4()}"
    dsn = (
        "postgresql://"
        f"{os.environ.get('POSTGRES_USER', 'brain')}:"
        f"{os.environ.get('POSTGRES_PASSWORD', 'brainsecret')}@"
        f"{os.environ.get('POSTGRES_HOST', '127.0.0.1')}:"
        f"{os.environ.get('POSTGRES_HOST_PORT', '5435')}/"
        f"{os.environ.get('POSTGRES_DB', 'brain')}"
    )
    previous_pool = storage._pool
    monkeypatch.setattr(storage, "DSN", dsn)
    storage._pool = None

    try:
        await storage.init_tables()
        inserted = await storage.upsert_job(
            {
                "person_id": person_id,
                "job_key": "scope-check",
                "title": "Platform Engineer",
                "company": "Acme",
                "url": "https://jobs.example.test/scope-check",
                "description": "Original evidence used by Brain.",
                "match_score": 81,
                "match_quality": "Excellent",
                "match_source": "brain",
                "match_trace_id": "trace-original",
                "evidence_coverage": {
                    "percentage": 73,
                    "unknown_dimensions": ["cultural_fit"],
                },
            }
        )
        assert inserted is True

        own_jobs = await storage.get_jobs(person_id=person_id)
        other_jobs = await storage.get_jobs(person_id=other_person_id)

        assert len(own_jobs) == 1
        assert own_jobs[0]["person_id"] == person_id
        assert own_jobs[0]["evidence_coverage"] == {
            "percentage": 73,
            "unknown_dimensions": ["cultural_fit"],
        }
        assert other_jobs == []

        fallback_updated = await storage.upsert_job(
            {
                "person_id": person_id,
                "job_key": "scope-check",
                "title": "Platform Engineer",
                "company": "Acme",
                "url": "https://jobs.example.test/scope-check",
                "description": "Transient fallback evidence.",
                "match_score": 12,
                "match_source": "local",
                "match_trace_id": "trace-local-fallback",
                "evidence_coverage": {"percentage": 5},
            }
        )
        assert fallback_updated is False
        preserved = (await storage.get_jobs(person_id=person_id))[0]
        assert preserved["description"] == "Original evidence used by Brain."
        assert preserved["match_score"] == 81
        assert preserved["match_trace_id"] == "trace-original"
        assert preserved["evidence_coverage"] == {
            "percentage": 73,
            "unknown_dimensions": ["cultural_fit"],
        }

        refreshed_existing = await storage.upsert_job(
            {
                "person_id": person_id,
                "job_key": "scope-check",
                "title": "Senior Platform Engineer",
                "company": "Acme",
                "url": "https://jobs.example.test/scope-check",
                "description": "Refreshed evidence used by the new Brain score.",
                "required_skills": "Python, Kubernetes",
                "match_score": 93,
                "match_source": "brain",
                "match_trace_id": "trace-refreshed",
                "evidence_coverage": {"percentage": 91},
            }
        )
        assert refreshed_existing is False
        refreshed = (await storage.get_jobs(person_id=person_id))[0]
        assert refreshed["title"] == "Senior Platform Engineer"
        assert refreshed["description"] == (
            "Refreshed evidence used by the new Brain score."
        )
        assert refreshed["required_skills"] == "Python, Kubernetes"
        assert refreshed["match_score"] == 93
        assert refreshed["match_trace_id"] == "trace-refreshed"
        assert refreshed["evidence_coverage"] == {"percentage": 91}

        with pytest.raises(Exception):
            await storage.upsert_jobs([
                {
                    "person_id": person_id,
                    "job_key": "rollback-first",
                    "match_score": 70,
                    "match_source": "brain",
                },
                {
                    "person_id": person_id,
                    "job_key": "rollback-invalid",
                    "match_score": 10 ** 100,
                    "match_source": "brain",
                },
            ])
        after_rollback = await storage.get_jobs(person_id=person_id)
        assert not any(job["job_key"].startswith("rollback-") for job in after_rollback)
    finally:
        if storage._pool is not None:
            async with storage._pool.acquire() as connection:
                await connection.execute(
                    "DELETE FROM discovered_jobs WHERE person_id = $1",
                    person_id,
                )
            await storage._pool.close()
        storage._pool = previous_pool
