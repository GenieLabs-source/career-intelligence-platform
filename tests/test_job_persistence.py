from __future__ import annotations

import pytest

from ai_gateway import AIResponse
from career_dna_service.job_scraper import run_scrape, scraper, storage
from career_dna_service.job_scraper.models import ParsedJob, build_job_key


def _job(url: str, **overrides) -> dict:
    data = {
        "person_id": "job-persistence-person",
        "job_key": build_job_key(url=url),
        "title": "Platform Engineer",
        "company": "Acme",
        "role": "Platform Engineer",
        "url": url,
        "description": "Build Python platforms.",
        "location": "Remote",
        "match_score": 62,
        "match_source": "local",
    }
    data.update(overrides)
    return data


def test_job_key_uses_url_identity_for_distinct_requisitions():
    first = ParsedJob(
        title="Platform Engineer",
        company="Acme",
        role="Platform Engineer",
        url="https://jobs.example.test/opening?requisition=100",
        description="Same role",
        location="Remote",
    )
    second = first.model_copy(
        update={"url": "https://jobs.example.test/opening?requisition=200"}
    )

    assert first.make_key() != second.make_key()
    assert first.make_key() == build_job_key(
        url="https://JOBS.example.test/opening?requisition=100#details"
    )
    assert build_job_key(
        url="https://jobs.example.test/opening?team=core&requisition=100"
    ) == build_job_key(
        url="https://jobs.example.test/opening?requisition=100&team=core"
    )


def test_job_key_ignores_tracking_parameters_and_trailing_slashes():
    canonical = build_job_key(
        url="https://jobs.example.test/opening?requisition=100&team=core"
    )

    assert canonical == build_job_key(
        url=(
            "https://JOBS.example.test/opening/?utm_source=email&team=core"
            "&requisition=100&gclid=tracking-value#apply"
        )
    )


def test_url_less_job_key_is_stable_when_description_changes():
    common = {
        "url": "",
        "source": "general",
        "company": "Acme",
        "title": "Platform Engineer",
        "location": "Remote",
    }

    assert build_job_key(**common, description="Original copy") == build_job_key(
        **common,
        description="Updated mutable copy",
    )


@pytest.mark.asyncio
async def test_ai_placeholder_urls_fall_back_to_distinct_job_identity(monkeypatch):
    placeholder = "https://www.naukri.com/job-listings-placeholder"
    observed_prompt = ""

    class Gateway:
        def is_configured(self):
            return True

        async def generate_json(self, **kwargs):
            nonlocal observed_prompt
            observed_prompt = kwargs["user"]
            return [
                {
                    "title": "Platform Engineer",
                    "company": "Acme",
                    "location": "Remote",
                    "description": "Build Python platforms.",
                    "apply_url": placeholder,
                    "source": "naukri",
                },
                {
                    "title": "Data Engineer",
                    "company": "Beta",
                    "location": "Pune",
                    "description": "Build reliable data pipelines.",
                    "apply_url": placeholder,
                    "source": "naukri",
                },
            ], AIResponse(
                text="[]",
                provider="test-provider",
                model="test-model",
            )

    monkeypatch.setattr(scraper, "gateway", Gateway())

    generated = await scraper.ai_generate_jobs(
        ["platform engineer remote"],
        {"person_id": "job-key-person"},
        count=2,
    )
    parsed = [run_scrape._parse_generated_job(job) for job in generated]
    persisted = []

    async def no_op(*_args, **_kwargs):
        return None

    async def generated_queries(_career_dna):
        return ["platform engineer remote"]

    async def no_serp_results(*_args, **_kwargs):
        return []

    async def generated_results(*_args, **_kwargs):
        return generated

    async def keep_local_scores(jobs, _career_dna):
        return jobs

    async def persist(jobs):
        persisted.extend(jobs)
        return len(jobs)

    monkeypatch.setattr(run_scrape, "init_tables", no_op)
    monkeypatch.setattr(run_scrape, "_brain_generate_queries", generated_queries)
    monkeypatch.setattr(run_scrape, "search_jobs_multi_window", no_serp_results)
    monkeypatch.setattr(run_scrape, "ai_generate_jobs", generated_results)
    monkeypatch.setattr(run_scrape, "_brain_score_jobs", keep_local_scores)
    monkeypatch.setattr(run_scrape, "upsert_jobs", persist)
    monkeypatch.setattr(run_scrape.asyncio, "sleep", no_op)

    result = await run_scrape.run_pipeline(
        career_dna={
            "person_id": "job-key-person",
            "target_title": "Platform Engineer",
        },
    )

    assert placeholder not in observed_prompt
    assert [job.url for job in generated] == ["", ""]
    assert all(job is not None for job in parsed)
    assert len({job.job_key for job in parsed if job is not None}) == 2
    assert result == {"searched": 1, "found": 2, "new": 2}
    assert len({job["job_key"] for job in persisted}) == 2


def test_dimension_average_preserves_unknown_and_real_zero_scores():
    dimensions = {
        "known_zero": {
            "score": 0,
            "score_available": True,
            "signal": "weak",
        },
        "unknown": {
            "score": 99,
            "score_available": False,
            "signal": "unknown",
        },
    }

    assert run_scrape._dimension_average(dimensions, ["known_zero"]) == 0
    assert run_scrape._dimension_average(dimensions, ["unknown"]) is None
    assert run_scrape._dimension_average(dimensions, ["missing"]) is None


@pytest.mark.asyncio
async def test_batch_persistence_rolls_back_as_one_transaction(monkeypatch):
    class Transaction:
        entered = False
        rolled_back = False

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self.rolled_back = exc_type is not None
            return False

    transaction = Transaction()

    class FakeConnection:
        calls = 0

        def transaction(self):
            return transaction

        async def fetchval(self, sql, *args):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("second row failed")
            return True

    connection = FakeConnection()

    class Acquire:
        async def __aenter__(self):
            return connection

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class Pool:
        def acquire(self):
            return Acquire()

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(storage, "get_pool", fake_pool)

    with pytest.raises(RuntimeError, match="second row failed"):
        await storage.upsert_jobs([
            _job("https://jobs.example.test/req-1"),
            _job("https://jobs.example.test/req-2"),
        ])

    assert transaction.entered is True
    assert transaction.rolled_back is True
    assert connection.calls == 2


def test_upsert_statement_keeps_evidence_and_match_metadata_atomic():
    sql = storage._UPSERT_JOB_SQL

    for assignment in (
        "title             = EXCLUDED.title",
        "description       = EXCLUDED.description",
        "required_skills   = EXCLUDED.required_skills",
        "match_score       = EXCLUDED.match_score",
        "match_trace_id    = EXCLUDED.match_trace_id",
        "evidence_coverage = EXCLUDED.evidence_coverage",
    ):
        assert assignment in sql
    assert "LOWER(COALESCE(discovered_jobs.match_source, '')) = 'brain'" in sql
    assert "LOWER(COALESCE(EXCLUDED.match_source, 'local')) <> 'brain'" in sql


@pytest.mark.asyncio
async def test_job_schema_migration_failure_is_not_hidden(monkeypatch):
    class Connection:
        async def execute(self, sql, *args):
            if "ADD COLUMN IF NOT EXISTS job_type" in sql:
                raise RuntimeError("migration failed")
            return None

        async def fetchval(self, sql, *args):
            return 1

    class Acquire:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class Pool:
        def acquire(self):
            return Acquire()

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(storage, "get_pool", fake_pool)

    with pytest.raises(RuntimeError, match="migration failed"):
        await storage.init_tables()


@pytest.mark.asyncio
async def test_brain_scores_are_correlated_by_url_not_title_company(monkeypatch):
    first_url = "https://jobs.example.test/requisitions/100"
    second_url = "https://jobs.example.test/requisitions/200"
    jobs = [
        _job(first_url, match_score=41),
        _job(second_url, match_score=42),
    ]
    observed_headers = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "scored_jobs": [{
                    "url": second_url,
                    "job_title": "Platform Engineer",
                    "company": "Acme",
                    "overall_score": 91,
                    "tier": "Strong",
                    "top_3_reasons": ["Direct platform evidence"],
                    "top_3_risks": [],
                    "dimensions": {},
                    "trace_id": "trace-second-requisition",
                    "evidence_coverage": {"percentage": 88},
                }]
            }

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, *args, **kwargs):
            observed_headers.update(kwargs.get("headers") or {})
            return Response()

    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "career-to-brain-secret")
    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", Client)

    scored = await run_scrape._brain_score_jobs(
        jobs,
        {"person_id": "job-persistence-person", "current_title": "Engineer"},
    )

    assert scored[0]["match_source"] == "local"
    assert scored[0]["match_score"] == 41
    assert scored[1]["match_source"] == "brain"
    assert scored[1]["match_score"] == 91
    assert scored[1]["match_trace_id"] == "trace-second-requisition"
    assert scored[1]["evidence_coverage"] == {"percentage": 88}
    assert scored[1]["career_dna_score"] is None
    assert scored[1]["industry_score"] is None
    assert scored[1]["salary_score"] is None
    assert scored[1]["growth_score"] is None
    assert observed_headers == {
        "X-Brain-Internal-Secret": "career-to-brain-secret",
    }


@pytest.mark.asyncio
async def test_brain_scoring_retries_only_failed_jobs_and_recovers(monkeypatch):
    first_url = "https://jobs.example.test/requisitions/retry"
    second_url = "https://jobs.example.test/requisitions/stable"
    jobs = [_job(first_url, match_score=41), _job(second_url, match_score=42)]
    calls = []

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, *args, **kwargs):
            requested = kwargs["json"]["jobs"]
            calls.append(requested)
            if len(calls) == 1:
                return Response({"scored_jobs": [
                    {
                        **requested[0],
                        "overall_score": None,
                        "error": "temporary audit timeout",
                        "trace_id": "trace-retry-first",
                    },
                    {
                        **requested[1],
                        "overall_score": 84,
                        "tier": "Strong",
                        "top_3_reasons": ["Stable evidence"],
                        "top_3_risks": [],
                        "dimensions": {},
                        "trace_id": "trace-stable",
                    },
                ]})
            return Response({"scored_jobs": [{
                **requested[0],
                "overall_score": 73,
                "tier": "Good",
                "top_3_reasons": ["Recovered evidence"],
                "top_3_risks": [],
                "dimensions": {},
                "trace_id": "trace-recovered",
            }]})

    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", Client)

    scored = await run_scrape._brain_score_jobs(
        jobs,
        {"person_id": "retry-person", "current_title": "Engineer"},
    )

    assert len(calls) == 2
    assert [item["url"] for item in calls[1]] == [first_url]
    assert scored[0]["match_score"] == 73
    assert scored[0]["match_source"] == "brain"
    assert scored[1]["match_score"] == 84
    assert scored[1]["match_source"] == "brain"


@pytest.mark.asyncio
async def test_brain_scoring_uses_stable_match_key_when_url_is_blank(monkeypatch):
    job = _job("", match_score=41)
    job.update({"source": "board", "location": "Remote"})

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"scored_jobs": [{
                "match_key": run_scrape._job_match_key(job),
                "url": "",
                "job_title": job["title"],
                "company": job["company"],
                "overall_score": 79,
                "tier": "Good",
                "top_3_reasons": ["Matched by stable key"],
                "top_3_risks": [],
                "dimensions": {},
                "trace_id": "trace-blank-url",
            }]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", Client)

    scored = await run_scrape._brain_score_jobs(
        [job],
        {"person_id": "stable-key-person", "current_title": "Engineer"},
    )

    assert scored[0]["match_score"] == 79
    assert scored[0]["match_source"] == "brain"


@pytest.mark.asyncio
async def test_brain_scoring_keeps_explicit_local_fallback_after_bounded_retries(
    monkeypatch,
    caplog,
):
    job = _job("https://jobs.example.test/requisitions/unavailable", match_score=46)
    calls = 0

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"scored_jobs": [{
                "match_key": run_scrape._job_match_key(job),
                "url": job["url"],
                "job_title": job["title"],
                "company": job["company"],
                "overall_score": None,
                "error": "audit unavailable",
                "trace_id": "trace-persistent-failure",
            }]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            return Response()

    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", Client)

    with caplog.at_level("WARNING", logger="job_scraper"):
        scored = await run_scrape._brain_score_jobs(
            [job],
            {"person_id": "fallback-person", "current_title": "Engineer"},
        )

    assert calls == run_scrape._BRAIN_SCORE_MAX_ATTEMPTS
    assert scored[0]["match_score"] == 46
    assert scored[0]["match_source"] == "local"
    assert scored[0]["analysis_mode"] == "fallback_required"
    assert scored[0]["ai_semantic_used"] is False
    assert scored[0]["fallback_used"] is True
    assert scored[0]["evidence_coverage"] is None
    assert scored[0]["match_trace_id"] == "trace-persistent-failure"
    assert "trace-persistent-failure" in caplog.text


@pytest.mark.asyncio
async def test_brain_scoring_preserves_success_when_failed_job_retry_transport_breaks(
    monkeypatch,
):
    retry_job = _job(
        "https://jobs.example.test/requisitions/retry-transport",
        match_score=44,
    )
    success_job = _job(
        "https://jobs.example.test/requisitions/scored-before-retry",
        match_score=45,
    )
    calls = 0

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"scored_jobs": [
                {
                    "match_key": run_scrape._job_match_key(retry_job),
                    "url": retry_job["url"],
                    "job_title": retry_job["title"],
                    "company": retry_job["company"],
                    "overall_score": None,
                    "error": "temporary failure",
                },
                {
                    "match_key": run_scrape._job_match_key(success_job),
                    "url": success_job["url"],
                    "job_title": success_job["title"],
                    "company": success_job["company"],
                    "overall_score": 87,
                    "tier": "Strong",
                    "top_3_reasons": ["Grounded match"],
                    "top_3_risks": [],
                    "dimensions": {},
                    "trace_id": "trace-success-before-retry",
                },
            ]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return Response()
            raise OSError("retry transport unavailable")

    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", Client)

    scored = await run_scrape._brain_score_jobs(
        [retry_job, success_job],
        {"person_id": "partial-success-person", "current_title": "Engineer"},
    )

    assert scored[0]["match_score"] == 44
    assert scored[0]["match_source"] == "local"
    assert scored[1]["match_score"] == 87
    assert scored[1]["match_source"] == "brain"
