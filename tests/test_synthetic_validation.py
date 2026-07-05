from __future__ import annotations

import os

import pytest

import career_dna_service.job_scraper.run_scrape as run_scrape
import career_dna_service.job_scraper.scraper as scraper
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


def test_memory_dsn_normalization_accepts_compose_asyncpg_url():
    dsn = "postgresql+asyncpg://brain:brainsecret@postgres:5432/brain"
    assert semantic._normalize_dsn(dsn) == "postgresql://brain:brainsecret@postgres:5432/brain"
    assert episodic._normalize_dsn(dsn) == "postgresql://brain:brainsecret@postgres:5432/brain"
    assert behavioral._normalize_dsn(dsn) == "postgresql://brain:brainsecret@postgres:5432/brain"


def test_agent_coordinator_preserves_explicit_career_dna_summary():
    explicit = "Backend engineer with Python, FastAPI, PostgreSQL and platform ownership."
    fetched = "No Career DNA available yet."
    assert merge_career_dna_summary(explicit, fetched) == explicit

    graph = "Career DNA for person: Roles: Senior Backend Engineer. Primary skills: python, sql"
    merged = merge_career_dna_summary(explicit, graph)
    assert explicit in merged
    assert "Graph Career DNA" in merged
    assert graph in merged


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

    async def fake_existing_keys():
        return set()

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

    async def fake_upsert(job_data):
        inserted.append(job_data)
        return True

    monkeypatch.setattr(run_scrape, "init_tables", fake_init_tables)
    monkeypatch.setattr(run_scrape, "get_existing_keys", fake_existing_keys)
    monkeypatch.setattr(run_scrape, "get_search_configs", fake_configs)
    monkeypatch.setattr(run_scrape, "search_jobs_multi_window", fake_search)
    monkeypatch.setattr(run_scrape, "ai_generate_jobs", fake_ai_generate_jobs)
    monkeypatch.setattr(run_scrape, "upsert_job", fake_upsert)

    result = await run_scrape.run_pipeline()

    assert queries_seen == ["configured backend engineer remote"]
    assert result == {"searched": 1, "found": 1, "new": 1}
    assert inserted[0]["title"] == "Backend Engineer"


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
async def test_resume_ingest_returns_clear_error_without_anthropic_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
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

    monkeypatch.setattr(scraper, "ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("ENABLE_DEMO_JOBS", raising=False)
    assert await ai_generate_jobs(["backend engineer remote"], career_dna, count=2) == []

    monkeypatch.setenv("ENABLE_DEMO_JOBS", "true")
    jobs = await ai_generate_jobs(["backend engineer remote"], career_dna, count=2)

    assert len(jobs) == 2
    assert jobs[0].source == "demo"
    assert jobs[0].via == "Local Demo"
    assert "Backend Engineer" in jobs[0].title
    assert "Python" in jobs[0].description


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
