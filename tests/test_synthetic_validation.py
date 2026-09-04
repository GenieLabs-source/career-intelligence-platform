from __future__ import annotations

import os

import pytest

import career_dna_service.job_scraper.run_scrape as run_scrape
import career_dna_service.job_scraper.scraper as scraper
import career_dna_service.job_scraper.storage as storage
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from brain_api.job_matching import job_match_response
from brain_api.career_context import merge_career_dna_summary
from career_dna_service.ingestion.file_parser import extract_text_from_bytes
from career_dna_service.ingestion.resume_pipeline import ingest_resume
from career_dna_service.job_scraper.models import RawSearchResult
from career_dna_service.job_scraper.run_scrape import _build_search_queries, _score_job_for_seeker
from career_dna_service.job_scraper.scraper import DEFAULT_SEARCH_CONFIGS, ai_generate_jobs
from memory import behavioral, episodic, semantic


BACKEND_ENGINEER_RESUME = """
Ananya Rao
Senior Backend Engineer

Experience
Senior Backend Engineer, FinGrid, 2021-present
Built Python and FastAPI services, PostgreSQL schemas, Redis-backed queues,
Docker/Kubernetes deployments, and Neo4j-backed risk graph features.

Software Engineer, LedgerWorks, 2018-2021
Built SQL-heavy financial reporting APIs and improved API latency by 38%.

Skills: Python, FastAPI, SQL, Redis, Docker, Kubernetes, Neo4j
"""

PRODUCT_GROWTH_RESUME = """
Kabir Mehta
Principal Product Manager

Experience
Principal Product Manager, HealthLoop, 2020-present
Owned product strategy, roadmap planning, user research, A/B testing,
experimentation, SQL analysis, and Metrics & KPIs for patient growth.

Product Manager, FitStack, 2016-2020
Launched onboarding funnels and improved activation by 24%.

Skills: Product Management, Product Strategy, Roadmap Planning, User Research,
A/B Testing, SQL, Metrics & KPIs
"""

DATA_ANALYST_SWITCHER_RESUME = """
Nisha Verma
Data Analyst

Experience
Data Analyst, MarketPulse, 2022-present
Uses SQL, Python, Pandas, statistics, A/B testing, and Tableau dashboards.

Marketing Analyst, RetailBay, 2019-2022
Built campaign reporting and cohort analysis.

Skills: SQL, Python, Pandas, Statistics, A/B Testing, Data Visualization, Tableau
"""


JOB_MATCH_DIMENSIONS = [
    "skill_alignment",
    "experience_relevance",
    "behavioral_fit",
    "motivational_alignment",
    "career_narrative_fit",
    "cultural_fit",
    "financial_alignment",
    "growth_trajectory",
    "hidden_strengths",
    "job_readiness",
    "retention_probability",
]


def _complete_dimensions(score: int = 82) -> dict:
    return {
        dimension: {
            "score": score,
            "rationale": f"{dimension.replace('_', ' ')} has enough evidence.",
            "signal": "strong",
        }
        for dimension in JOB_MATCH_DIMENSIONS
    }


def test_memory_dsn_normalization_accepts_compose_asyncpg_url():
    dsn = "postgresql+asyncpg://brain:brainsecret@postgres:5432/brain"
    assert semantic._normalize_dsn(dsn) == "postgresql://brain:brainsecret@postgres:5432/brain"
    assert episodic._normalize_dsn(dsn) == "postgresql://brain:brainsecret@postgres:5432/brain"
    assert behavioral._normalize_dsn(dsn) == "postgresql://brain:brainsecret@postgres:5432/brain"


def test_career_dna_summary_uses_caller_only_as_no_graph_fallback():
    explicit = "Backend engineer with Python, FastAPI, PostgreSQL and platform ownership."
    fetched = "No Career DNA available yet."
    assert merge_career_dna_summary(explicit, fetched) == explicit

    graph = "Career DNA for person: Roles: Senior Backend Engineer. Primary skills: python, sql"
    assert merge_career_dna_summary(explicit, graph) == graph


def test_job_match_response_exposes_agent_failure_instead_of_fake_weak_score():
    response = job_match_response(
        {"job_title": "Backend Engineer", "company": "Acme", "url": "https://example.test"},
        {
            "result": {
                "error": "agent_failed",
                "message": "LLM provider is not configured.",
            },
            "warnings": ["Agent failed"],
        },
    )

    assert response["overall_score"] is None
    assert response["tier"] == "Unavailable"
    assert "LLM provider" in response["error"]
    assert response["match_source"] == "brain_unavailable"
    assert response["analysis_mode"] == "fallback_required"
    assert response["ai_semantic_used"] is False
    assert response["fallback_used"] is True


def test_job_match_response_marks_successful_brain_match_as_ai_semantic():
    response = job_match_response(
        {"job_title": "Backend Engineer", "company": "Acme", "url": "https://example.test"},
        {
            "result": {
                "overall_score": 82,
                "tier": "Strong",
                "dimensions": _complete_dimensions(82),
                "evidence_coverage": {
                    "percentage": 90,
                    "supported_weight": 0.9,
                    "supported_dimensions": JOB_MATCH_DIMENSIONS[:-1],
                    "unknown_dimensions": ["retention_probability"],
                },
                "top_3_reasons_to_apply": ["Strong Python/FastAPI background"],
                "top_3_risks": [],
            },
            "warnings": [],
        },
        trace_id="trace-ai-semantic-1",
    )

    assert response["overall_score"] == 82
    assert response["evidence_coverage"]["percentage"] == 90
    assert response["evidence_coverage"]["unknown_dimensions"] == [
        "retention_probability"
    ]
    assert response["match_source"] == "brain"
    assert response["analysis_mode"] == "ai_semantic"
    assert response["ai_semantic_used"] is True
    assert response["fallback_used"] is False
    assert response["trace_id"] == "trace-ai-semantic-1"


def test_job_match_response_rejects_partial_dimension_payload_as_fallback_required():
    response = job_match_response(
        {"job_title": "Backend Engineer", "company": "Acme", "url": "https://example.test"},
        {
            "result": {
                "overall_score": 82,
                "tier": "Strong",
                "dimensions": {
                    "skill_alignment": {
                        "score": 90,
                        "rationale": "Python/FastAPI fit",
                        "signal": "strong",
                    }
                },
            },
            "warnings": [],
        },
        trace_id="trace-partial-dims",
    )

    assert response["overall_score"] is None
    assert response["match_source"] == "brain_unavailable"
    assert response["analysis_mode"] == "fallback_required"
    assert response["fallback_used"] is True
    assert "incomplete 11-dimension" in response["error"]
    assert response["trace_id"] == "trace-partial-dims"


@pytest.mark.asyncio
async def test_brain_score_jobs_carries_ai_trace_metadata(monkeypatch):
    observed_request = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "scored_jobs": [
                    {
                        "url": "https://example.test/jobs/backend",
                        "job_title": "Backend Engineer",
                        "company": "Acme",
                        "overall_score": 88,
                        "tier": "Excellent",
                        "top_3_reasons": ["Strong Python/FastAPI match"],
                        "top_3_risks": [],
                        "dimensions": _complete_dimensions(88),
                        "trace_id": "trace-batch-ai-1",
                        "analysis_mode": "ai_semantic",
                        "ai_semantic_used": True,
                        "fallback_used": False,
                        "evidence_coverage": {
                            "percentage": 73,
                            "unknown_dimensions": ["cultural_fit"],
                        },
                    }
                ]
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json, headers):
            observed_request.update(json)
            return FakeResponse()

    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", FakeClient)

    jobs = [
        {
            "title": "Backend Engineer",
            "company": "Acme",
            "url": "https://example.test/jobs/backend",
            "description": "Build Python FastAPI services.",
            "match_score": 62,
            "match_source": "local",
        }
    ]
    career_dna = {
        "person_id": "trace-person",
        "target_title": "Backend Engineer",
        "skills": ["Python", "FastAPI"],
    }

    scored = await run_scrape._brain_score_jobs(jobs, career_dna)

    assert scored[0]["match_score"] == 88
    assert scored[0]["match_source"] == "brain"
    assert scored[0]["match_trace_id"] == "trace-batch-ai-1"
    assert scored[0]["analysis_mode"] == "ai_semantic"
    assert scored[0]["ai_semantic_used"] is True
    assert scored[0]["fallback_used"] is False
    assert scored[0]["evidence_coverage"] == {
        "percentage": 73,
        "unknown_dimensions": ["cultural_fit"],
    }
    assert scored[0]["match_scored_at"] is not None
    assert "Target title" not in observed_request["career_dna_summary"]
    assert "Backend Engineer" in observed_request["goals"]
    assert "Skills: Python, FastAPI" in observed_request["career_dna_summary"]


@pytest.mark.asyncio
async def test_discovered_job_storage_persists_lightweight_trace_metadata(monkeypatch):
    class FakeConn:
        def __init__(self):
            self.sql = ""
            self.args = ()

        async def fetchval(self, sql, *args):
            self.sql = sql
            self.args = args
            return True

        def transaction(self):
            return Transaction()

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class Acquire:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class FakePool:
        def __init__(self, conn):
            self.conn = conn

        def acquire(self):
            return Acquire(self.conn)

    conn = FakeConn()

    async def fake_get_pool():
        return FakePool(conn)

    monkeypatch.setattr(storage, "get_pool", fake_get_pool)

    inserted = await storage.upsert_job({
        "person_id": "trace-person",
        "job_key": "acme-backend",
        "title": "Backend Engineer",
        "company": "Acme",
        "url": "https://example.test/jobs/backend",
        "match_score": 88,
        "match_source": "brain",
        "match_trace_id": "trace-store-1",
        "analysis_mode": "ai_semantic",
        "ai_semantic_used": True,
        "fallback_used": False,
        "evidence_coverage": {
            "percentage": 73,
            "unknown_dimensions": ["cultural_fit"],
        },
    })

    assert inserted is True
    assert "match_trace_id" in conn.sql
    assert "analysis_mode" in conn.sql
    assert "ai_semantic_used" in conn.sql
    assert "evidence_coverage" in conn.sql
    assert "ON CONFLICT (person_id, job_key)" in conn.sql
    assert "COALESCE(discovered_jobs.match_source" in conn.sql
    assert conn.args[0] == "trace-person"
    assert "trace-store-1" in conn.args
    assert "ai_semantic" in conn.args
    assert '{"percentage": 73, "unknown_dimensions": ["cultural_fit"]}' in conn.args


@pytest.mark.asyncio
async def test_discovered_job_storage_updates_existing_rows_with_trace_metadata(monkeypatch):
    class FakeConn:
        def __init__(self):
            self.sql = ""
            self.args = ()

        async def fetchval(self, sql, *args):
            self.sql = sql
            self.args = args
            return False

        def transaction(self):
            return Transaction()

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class Acquire:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class FakePool:
        def __init__(self, conn):
            self.conn = conn

        def acquire(self):
            return Acquire(self.conn)

    conn = FakeConn()

    async def fake_get_pool():
        return FakePool(conn)

    monkeypatch.setattr(storage, "get_pool", fake_get_pool)

    inserted = await storage.upsert_job({
        "person_id": "trace-person",
        "job_key": "acme-backend",
        "title": "Backend Engineer",
        "company": "Acme",
        "url": "https://example.test/jobs/backend",
        "match_score": 91,
        "match_source": "brain",
        "match_trace_id": "trace-existing-row",
        "analysis_mode": "ai_semantic",
        "ai_semantic_used": True,
        "fallback_used": False,
    })

    assert inserted is False
    assert "ON CONFLICT" in conn.sql
    assert "match_trace_id" in conn.sql
    assert "description       = EXCLUDED.description" in conn.sql
    assert "trace-existing-row" in conn.args


@pytest.mark.asyncio
async def test_discovered_job_reads_are_scoped_to_person(monkeypatch):
    class FakeConn:
        def __init__(self):
            self.sql = ""
            self.args = ()

        async def fetch(self, sql, *args):
            self.sql = sql
            self.args = args
            return []

    class Acquire:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class FakePool:
        def __init__(self, conn):
            self.conn = conn

        def acquire(self):
            return Acquire(self.conn)

    conn = FakeConn()

    async def fake_get_pool():
        return FakePool(conn)

    monkeypatch.setattr(storage, "get_pool", fake_get_pool)

    await storage.get_jobs(person_id="person-a", min_score=40, limit=10)

    assert "person_id = $2" in conn.sql
    assert conn.args == (40, "person-a", 10, 0)


def test_default_job_search_configs_exist_for_clean_database_seed():
    assert len(DEFAULT_SEARCH_CONFIGS) >= 3
    assert {c["source"] for c in DEFAULT_SEARCH_CONFIGS} == {"general"}
    assert any("product manager" in c["query"] for c in DEFAULT_SEARCH_CONFIGS)


@pytest.mark.asyncio
async def test_generic_scrape_uses_configured_queries(monkeypatch):
    queries_seen: list[str] = []
    inserted: list[dict] = []

    async def fake_init_tables():
        return None

    async def fake_configs(source=None):
        return [{"query": "configured backend engineer remote", "source": "general"}]

    async def fake_search(query, source="general", target_count=10, client=None):
        queries_seen.append(query)
        return [RawSearchResult(
            title="Backend Engineer",
            company="Acme",
            url="https://example.test/jobs/backend",
            description="Build Python and SQL APIs. 3+ years of experience.",
            location="Remote",
            source=source,
        )]

    async def fake_ai_generate_jobs(queries, career_dna, count=15):
        return []

    async def fake_upsert(job_batch):
        inserted.extend(job_batch)
        return len(job_batch)

    monkeypatch.setattr(run_scrape, "init_tables", fake_init_tables)
    monkeypatch.setattr(run_scrape, "get_search_configs", fake_configs)
    monkeypatch.setattr(run_scrape, "search_jobs_multi_window", fake_search)
    monkeypatch.setattr(run_scrape, "ai_generate_jobs", fake_ai_generate_jobs)
    monkeypatch.setattr(run_scrape, "upsert_jobs", fake_upsert)

    result = await run_scrape.run_pipeline()

    assert queries_seen == ["configured backend engineer remote"]
    assert result == {"searched": 1, "found": 1, "new": 1}
    assert inserted[0]["title"] == "Backend Engineer"
    assert inserted[0]["person_id"] == "global"


@pytest.mark.asyncio
async def test_scrape_refreshes_existing_job_rows_with_new_match_metadata(monkeypatch):
    refreshed: list[dict] = []

    async def fake_init_tables():
        return None

    async def fake_configs(source=None):
        return [{"query": "configured backend engineer remote", "source": "general"}]

    async def fake_search(query, source="general", target_count=10, client=None):
        return [RawSearchResult(
            title="Backend Engineer",
            company="Acme",
            url="https://example.test/jobs/existing-backend",
            description="Build Python and SQL APIs. 3+ years of experience.",
            location="Remote",
            source=source,
        )]

    async def fake_ai_generate_jobs(queries, career_dna, count=15):
        return []

    async def fake_brain_score_jobs(scored_jobs, career_dna):
        for job in scored_jobs:
            job["match_source"] = "brain"
            job["match_trace_id"] = "trace-refresh-existing"
            job["analysis_mode"] = "ai_semantic"
            job["ai_semantic_used"] = True
            job["fallback_used"] = False
        return scored_jobs

    async def fake_upsert(job_batch):
        refreshed.extend(job_batch)
        return 0

    monkeypatch.setattr(run_scrape, "init_tables", fake_init_tables)
    monkeypatch.setattr(run_scrape, "get_search_configs", fake_configs)
    monkeypatch.setattr(run_scrape, "search_jobs_multi_window", fake_search)
    monkeypatch.setattr(run_scrape, "ai_generate_jobs", fake_ai_generate_jobs)
    monkeypatch.setattr(run_scrape, "_brain_score_jobs", fake_brain_score_jobs)
    monkeypatch.setattr(run_scrape, "upsert_jobs", fake_upsert)

    result = await run_scrape.run_pipeline()

    assert result == {"searched": 1, "found": 1, "new": 0}
    assert refreshed[0]["match_source"] == "brain"
    assert refreshed[0]["match_trace_id"] == "trace-refresh-existing"


@pytest.mark.asyncio
async def test_episodic_write_event_persists_source_argument(monkeypatch):
    class FakeConn:
        def __init__(self):
            self.execute_sql = []
            self.fetch_sql = ""
            self.fetch_args = ()
            self.closed = False

        async def execute(self, sql):
            self.execute_sql.append(sql)

        async def fetchval(self, sql, *args):
            self.fetch_sql = sql
            self.fetch_args = args
            return "row-id"

        async def close(self):
            self.closed = True

    fake = FakeConn()

    async def fake_conn():
        return fake

    monkeypatch.setattr(episodic, "_source_column_ready", False)
    monkeypatch.setattr(episodic, "_conn", fake_conn)

    row_id = await episodic.write_event(
        person_id="synthetic-source-test",
        turn_type="resume_uploaded",
        content={"skills_count": 3},
        source="resume_pipeline",
    )

    assert row_id == "row-id"
    assert "ADD COLUMN IF NOT EXISTS source TEXT" in fake.execute_sql[0]
    assert "source" in fake.fetch_sql
    assert fake.fetch_args[-1] == "resume_pipeline"
    assert fake.closed is True


@pytest.mark.asyncio
async def test_episodic_write_event_reuses_keyed_event_on_retry(monkeypatch):
    state = {
        "event_id": None,
        "insert_count": 0,
        "idempotency_locks": 0,
        "connections_closed": 0,
    }

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class FakeConn:
        def transaction(self):
            return Transaction()

        async def execute(self, sql, *_args):
            if "episodic-idempotency:" in sql:
                state["idempotency_locks"] += 1

        async def fetchrow(self, sql, *_args):
            assert "privacy_erasure_tombstones" in sql
            if state["event_id"] is None:
                return None
            return {
                "id": state["event_id"],
                "session_id": None,
                "surface": "web_app",
                "content": {"skills_count": 3},
            }

        async def fetchval(self, sql, *_args):
            assert "INSERT INTO episodic_memory" in sql
            state["insert_count"] += 1
            state["event_id"] = "stable-event-id"
            return state["event_id"]

        async def close(self):
            state["connections_closed"] += 1

    async def fake_conn():
        return FakeConn()

    monkeypatch.setattr(episodic, "_source_column_ready", True)
    monkeypatch.setattr(episodic, "_conn", fake_conn)

    event_ids = [
        await episodic.write_event(
            person_id="resume-retry-person",
            turn_type="resume_uploaded",
            content={"skills_count": 3},
            source="resume_pipeline",
            idempotency_key="resume_uploaded:fingerprint-1",
        )
        for _ in range(2)
    ]

    with pytest.raises(
        episodic.IdempotencyConflictError,
        match="already used for different input",
    ):
        await episodic.write_event(
            person_id="resume-retry-person",
            turn_type="resume_uploaded",
            content={"skills_count": 4},
            source="resume_pipeline",
            idempotency_key="resume_uploaded:fingerprint-1",
        )

    assert event_ids == ["stable-event-id", "stable-event-id"]
    assert state["insert_count"] == 1
    assert state["idempotency_locks"] == 3
    assert state["connections_closed"] == 3


@pytest.mark.asyncio
async def test_resume_ingest_returns_clear_error_without_anthropic_key(monkeypatch):
    monkeypatch.setattr(resume_pipeline.gateway, "is_configured", lambda: False)
    result = await ingest_resume("synthetic-no-key", BACKEND_ENGINEER_RESUME)
    assert result["status"] == "error"
    assert result["reason"] == "missing_anthropic_api_key"


@pytest.mark.asyncio
async def test_demo_jobs_are_available_only_when_explicitly_enabled(monkeypatch):
    career_dna = {
        "target_title": "Backend Engineer",
        "skills": ["Python", "FastAPI", "SQL"],
        "preferred_locations": ["Remote"],
        "experience_years": "5 years",
        "job_types": ["Remote"],
    }

    monkeypatch.setattr(scraper.gateway, "is_configured", lambda: False)
    monkeypatch.delenv("ENABLE_DEMO_JOBS", raising=False)
    assert await ai_generate_jobs(["backend engineer remote"], career_dna, count=2) == []

    monkeypatch.setenv("ENABLE_DEMO_JOBS", "true")
    jobs = await ai_generate_jobs(["backend engineer remote"], career_dna, count=2)

    assert len(jobs) == 2
    assert jobs[0].source == "demo"
    assert jobs[0].via == "Local Demo"
    assert "Backend Engineer" in jobs[0].title
    assert "Python" in jobs[0].description


@pytest.mark.asyncio
async def test_demo_jobs_do_not_duplicate_seniority(monkeypatch):
    monkeypatch.setattr(scraper.gateway, "is_configured", lambda: False)
    monkeypatch.setenv("ENABLE_DEMO_JOBS", "true")

    jobs = await ai_generate_jobs(
        ["senior backend engineer remote"],
        {
            "target_title": "Senior Backend Engineer",
            "skills": ["Python", "FastAPI"],
            "preferred_locations": ["Remote"],
        },
        count=6,
    )

    assert [job.title for job in jobs] == [
        "Senior Backend Engineer",
        "Senior Backend Engineer, Growth",
        "Lead Backend Engineer",
        "Senior Backend Engineer - Platform",
        "Associate Backend Engineer",
        "Staff Backend Engineer",
    ]


def test_txt_parser_handles_realistic_backend_resume_text():
    extracted = extract_text_from_bytes(BACKEND_ENGINEER_RESUME.encode(), "txt")
    assert "Senior Backend Engineer" in extracted
    assert "FastAPI" in extracted
    assert len(extracted) > 100


def test_query_builder_uses_role_experience_skills_and_locations():
    career_dna = {
        "target_title": "Product Manager",
        "experience_years": "8 years",
        "skills": ["SQL", "A/B Testing", "Roadmap Planning"],
        "preferred_locations": ["Bangalore", "Remote"],
        "job_types": ["Full-time", "Remote"],
        "job_functions": ["Product Management", "Growth Product"],
    }

    queries = _build_search_queries(career_dna)

    assert "Senior Product Manager Bangalore" in queries
    assert "Senior Product Manager SQL Bangalore" in queries
    assert "Product Manager remote" in queries
    assert len(queries) == len(set(queries))


@pytest.mark.parametrize(
    ("resume_text", "career_dna", "job_data", "expected_min"),
    [
        (
            BACKEND_ENGINEER_RESUME,
            {
                "target_title": "Backend Engineer",
                "skills": ["Python", "FastAPI", "SQL", "Redis", "Docker", "Kubernetes"],
                "experience_years": "6 years",
                "preferred_locations": ["Bangalore", "Remote"],
                "job_types": ["Remote"],
                "salary_expectation": "35-45 LPA",
            },
            {
                "title": "Senior Backend Platform Engineer",
                "description": "Build Python FastAPI services with SQL, Redis, Docker and Kubernetes. 5+ years required.",
                "location": "Remote",
                "salary": "40-55 LPA",
                "job_type": "Full-time Remote",
            },
            80,
        ),
        (
            PRODUCT_GROWTH_RESUME,
            {
                "target_title": "Product Manager",
                "skills": ["Product Strategy", "Roadmap Planning", "A/B Testing", "SQL"],
                "experience_years": "8 years",
                "preferred_locations": ["Bangalore"],
                "job_types": ["Full-time"],
                "salary_expectation": "45-60 LPA",
            },
            {
                "title": "Senior Product Manager, Growth",
                "description": "Own product strategy, roadmap planning, SQL analysis, A/B testing and user research. 6+ years required.",
                "location": "Bangalore",
                "salary": "50-65 LPA",
                "job_type": "Full-time",
            },
            80,
        ),
        (
            DATA_ANALYST_SWITCHER_RESUME,
            {
                "target_title": "Data Analyst",
                "skills": ["SQL", "Python", "Pandas", "Statistics", "Tableau"],
                "experience_years": "4 years",
                "preferred_locations": ["Pune", "Remote"],
                "job_types": ["Hybrid"],
                "salary_expectation": "18-25 LPA",
            },
            {
                "title": "Data Analyst",
                "description": "Analyze product data using SQL, Python, Pandas, statistics and Tableau dashboards. 3+ years required.",
                "location": "Pune",
                "salary": "20-28 LPA",
                "job_type": "Hybrid",
            },
            75,
        ),
    ],
)
def test_synthetic_resumes_score_aligned_jobs_high(resume_text, career_dna, job_data, expected_min):
    assert len(resume_text) > 100
    scored = _score_job_for_seeker(job_data.copy(), career_dna)
    assert scored["match_score"] >= expected_min
    assert scored["match_quality"] in {"High", "Medium"}
    assert scored["match_reasons"]


def test_unrelated_job_scores_lower_for_data_analyst_switcher():
    career_dna = {
        "target_title": "Data Analyst",
        "skills": ["SQL", "Python", "Pandas", "Statistics", "Tableau"],
        "experience_years": "4 years",
        "preferred_locations": ["Pune", "Remote"],
        "job_types": ["Hybrid"],
    }
    unrelated_job = {
        "title": "Senior Machine Learning Engineer",
        "description": "Own production ML systems, model serving, feature stores and 8+ years of platform engineering.",
        "location": "Hyderabad",
        "salary": "",
        "job_type": "Full-time",
    }

    scored = _score_job_for_seeker(unrelated_job, career_dna)
    assert scored["match_score"] < 70
