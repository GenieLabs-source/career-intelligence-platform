from __future__ import annotations

from contextlib import asynccontextmanager
import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from authn import SessionConfig
from ai_gateway import AIResponse
import career_dna_service.ingestion.discovery_pipeline as discovery
import career_dna_service.job_scraper.run_scrape as run_scrape
import career_dna_service.job_scraper.storage as job_storage
import career_dna_service.main as career_main
from career_dna_service.graph.queries import referrals
from career_dna_service.privacy import auth
from memory import episodic


def _request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (key.lower().encode(), value.encode())
        for key, value in (headers or {}).items()
    ]
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
    })


def test_career_to_brain_auth_uses_owner_only_in_development(monkeypatch):
    monkeypatch.delenv("BRAIN_INTERNAL_SHARED_SECRET", raising=False)
    monkeypatch.setenv("BRAIN_ENV", "development")

    assert run_scrape._brain_internal_headers("person-a") == {
        "X-Person-Id": "person-a"
    }

    monkeypatch.setenv("BRAIN_ENV", "production")
    assert run_scrape._brain_internal_headers("person-a") == {}


@pytest.mark.asyncio
async def test_development_owner_header_cannot_cross_subject(monkeypatch):
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")

    with pytest.raises(HTTPException) as error:
        await auth.authorize_person(
            _request({"X-Person-Id": "person-a"}),
            "person-b",
        )

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_person_id_with_surrounding_whitespace_is_rejected(monkeypatch):
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")

    with pytest.raises(HTTPException) as error:
        await auth.authorize_person(
            _request({"X-Person-Id": "person-a"}),
            " person-a ",
        )

    assert error.value.status_code == 422
    assert "surrounding whitespace" in error.value.detail


@pytest.mark.asyncio
async def test_production_oidc_policy_fails_closed_when_incomplete(monkeypatch):
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.delenv("AUTH_ISSUER", raising=False)
    monkeypatch.delenv("AUTH_JWKS_URL", raising=False)
    monkeypatch.delenv("AUTH_AUDIENCE", raising=False)

    with pytest.raises(HTTPException) as error:
        await auth.authorize_person(_request(), "person-a")

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_internal_secret_can_access_person_scope(monkeypatch):
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")

    async def active(_person_id):
        return None

    monkeypatch.setattr(auth, "ensure_person_not_erased", active)
    principal = await auth.authorize_person(
        _request({"X-Brain-Internal-Secret": "service-secret"}),
        "person-a",
    )

    assert principal.internal is True


@pytest.mark.asyncio
async def test_internal_only_route_rejects_bad_secret_without_oidc_fallback(
    monkeypatch,
):
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")
    monkeypatch.delenv("AUTH_ISSUER", raising=False)
    monkeypatch.delenv("AUTH_JWKS_URL", raising=False)
    monkeypatch.delenv("AUTH_AUDIENCE", raising=False)

    with pytest.raises(HTTPException) as error:
        await auth.require_internal(
            _request({"X-Brain-Internal-Secret": "wrong"}),
        )

    assert error.value.status_code == 401


@pytest.mark.asyncio
async def test_production_readiness_requires_complete_selected_oidc(monkeypatch):
    async def dependencies():
        return {"postgres": True, "redis": True, "neo4j": True}

    monkeypatch.setattr(career_main, "_runtime_dependency_readiness", dependencies)
    monkeypatch.setattr(career_main.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(
        career_main._embedding_gateway,
        "is_configured",
        lambda: True,
    )
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")
    monkeypatch.setenv("AUTH_ISSUER", "https://identity.example.test")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://identity.example.test/jwks")
    monkeypatch.setenv("AUTH_AUDIENCE", "career-dna")

    ready = await career_main.readiness()

    assert ready["status"] == "ready"
    assert ready["authentication"]["policy"] == "oidc"
    assert ready["authentication"]["oidc"]["missing_env"] == []


@pytest.mark.asyncio
async def test_readiness_reports_missing_oidc_env_without_values(monkeypatch):
    async def dependencies():
        return {"postgres": True, "redis": True, "neo4j": True}

    monkeypatch.setattr(career_main, "_runtime_dependency_readiness", dependencies)
    monkeypatch.setattr(career_main.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(
        career_main._embedding_gateway,
        "is_configured",
        lambda: True,
    )
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")
    monkeypatch.setenv("AUTH_ISSUER", "https://identity.example.test")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://identity.example.test/jwks")
    monkeypatch.delenv("AUTH_AUDIENCE", raising=False)

    response = await career_main.readiness()
    payload = response.body.decode()

    assert response.status_code == 503
    assert '"AUTH_AUDIENCE"' in payload
    assert "identity.example.test" not in payload


@pytest.mark.asyncio
async def test_readiness_rejects_development_policy_in_production(monkeypatch):
    async def dependencies():
        return {"postgres": True, "redis": True, "neo4j": True}

    monkeypatch.setattr(career_main, "_runtime_dependency_readiness", dependencies)
    monkeypatch.setattr(career_main.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(
        career_main._embedding_gateway,
        "is_configured",
        lambda: True,
    )
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")

    response = await career_main.readiness()

    assert response.status_code == 503
    assert b"development_policy_forbidden_in_production" in response.body


def test_default_production_auth_policy_accepts_configured_google_session(
    monkeypatch,
):
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.delenv("CAREER_DNA_AUTH_POLICY", raising=False)
    monkeypatch.delenv("AUTH_ISSUER", raising=False)
    monkeypatch.delenv("AUTH_JWKS_URL", raising=False)
    monkeypatch.delenv("AUTH_AUDIENCE", raising=False)
    monkeypatch.setattr(
        auth,
        "_session_config",
        SessionConfig(
            secret="session-ready-" + ("x" * 48),
            cookie_name="test_session",
            ttl_seconds=3600,
            secure_cookie=True,
            required=True,
        ),
    )
    monkeypatch.setattr(
        auth,
        "app_settings",
        SimpleNamespace(
            google_client_id="test-client.apps.googleusercontent.com",
        ),
    )

    readiness = auth.auth_readiness()

    assert readiness["ready"] is True
    assert readiness["policy"] == "hybrid"
    assert readiness["google_session"]["configured"] is True
    assert readiness["oidc"]["configured"] is False


def test_production_google_session_readiness_requires_secure_cookie(monkeypatch):
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.delenv("CAREER_DNA_AUTH_POLICY", raising=False)
    monkeypatch.delenv("AUTH_ISSUER", raising=False)
    monkeypatch.delenv("AUTH_JWKS_URL", raising=False)
    monkeypatch.delenv("AUTH_AUDIENCE", raising=False)
    monkeypatch.setattr(
        auth,
        "_session_config",
        SessionConfig(
            secret="session-ready-" + ("x" * 48),
            cookie_name="test_session",
            ttl_seconds=3600,
            secure_cookie=False,
            required=True,
        ),
    )
    monkeypatch.setattr(
        auth,
        "app_settings",
        SimpleNamespace(
            google_client_id="test-client.apps.googleusercontent.com",
        ),
    )

    readiness = auth.auth_readiness()

    assert readiness["ready"] is False
    assert readiness["google_session"]["configured"] is False


def test_jwks_client_is_cached_by_url(monkeypatch):
    created = []

    class Client:
        def __init__(self, url):
            created.append(url)

    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "jwt", SimpleNamespace(PyJWKClient=Client))
    auth._jwk_clients.clear()
    first = auth._jwk_client("https://id-a.example.test/jwks")
    repeated = auth._jwk_client("https://id-a.example.test/jwks")
    second = auth._jwk_client("https://id-b.example.test/jwks")

    assert first is repeated
    assert second is not first
    assert created == [
        "https://id-a.example.test/jwks",
        "https://id-b.example.test/jwks",
    ]


@pytest.mark.asyncio
async def test_onboarding_evidence_deep_merges_and_retains_exact_submissions(
    monkeypatch,
):
    stored = {}

    async def fake_query(_query, _params):
        if not stored:
            return []
        return [{
            "data_json": stored["data_json"],
            "history_json": stored["history_json"],
        }]

    async def fake_batch(statements):
        params = statements[0][1]
        stored.update(params)

    monkeypatch.setattr(discovery, "run_query", fake_query)
    monkeypatch.setattr(discovery, "run_write_batch", fake_batch)

    first = {
        "preferences": {
            "locations": ["Pune"],
            "work": {"pace": "steady"},
        },
        "miscellaneous": {"custom": "keep-me"},
    }
    second = {
        "preferences": {
            "locations": ["Remote"],
            "work": {"collaboration": "small_team"},
        },
        "new_field": {"unmapped": [1, 2]},
    }
    await discovery._persist_onboarding_evidence("person-a", first)
    await discovery._persist_onboarding_evidence("person-a", second)

    import json

    merged = json.loads(stored["data_json"])
    history = json.loads(stored["history_json"])
    assert merged["preferences"]["locations"] == ["Pune", "Remote"]
    assert merged["preferences"]["work"] == {
        "pace": "steady",
        "collaboration": "small_team",
    }
    assert merged["miscellaneous"] == {"custom": "keep-me"}
    assert merged["new_field"] == {"unmapped": [1, 2]}
    assert history == [first, second]


@pytest.mark.asyncio
async def test_discovery_answer_write_is_idempotent_by_request_id(monkeypatch):
    writes = []
    interaction_writes = []

    async def capture_interaction(**kwargs):
        interaction_writes.append(kwargs)
        return "interaction-event-1"

    async def capture_write(statements):
        assert len(statements) == 1
        query, parameters = statements[0]
        writes.append((query, dict(parameters)))
        return [[{
            "evidence_id": parameters["evidence_id"],
            "data_hash": parameters["data_hash"],
        }]]

    monkeypatch.setattr(discovery, "run_write_batch", capture_write)
    monkeypatch.setattr(
        discovery.episodic_memory,
        "write_event",
        capture_interaction,
    )

    for _ in range(2):
        await discovery._persist_discovery_answer(
            "person-a",
            "session-a",
            3,
            "I reduced deployment time by 40%.",
            request_id="request-1234",
        )

    assert writes[0][1]["evidence_id"] == writes[1][1]["evidence_id"]
    assert writes[0][1]["data_hash"] == writes[1][1]["data_hash"]
    assert writes[0][1]["request_id"] == "request-1234"
    assert writes[0][1]["interaction_event_id"] == "interaction-event-1"
    assert "ON CREATE SET" in writes[0][0]
    assert "ae.data_hash = $data_hash" in writes[0][0]
    assert "ae.resume_eligible = false" in writes[0][0]
    assert interaction_writes[0]["turn_type"] == "discovery_answer"
    assert interaction_writes[0]["content"]["message"] == (
        "I reduced deployment time by 40%."
    )
    assert interaction_writes[0]["content"]["resume_eligible"] is False
    assert interaction_writes[0]["content"]["profile_eligible"] is False
    assert interaction_writes[0]["idempotency_key"] == "discovery:request-1234"


@pytest.mark.asyncio
async def test_discovery_graph_failure_reports_already_durable_raw_answer(monkeypatch):
    interactions = []

    async def persist_interaction(**kwargs):
        interactions.append(kwargs)
        return "interaction-event-durable"

    async def graph_unavailable(_statements):
        raise ConnectionError("neo4j unavailable")

    monkeypatch.setattr(
        discovery.episodic_memory,
        "write_event",
        persist_interaction,
    )
    monkeypatch.setattr(discovery, "run_write_batch", graph_unavailable)

    with pytest.raises(
        discovery.DiscoveryAnswerStoredError,
        match="answer stored",
    ):
        await discovery._persist_discovery_answer(
            "person-a",
            "session-a",
            1,
            "Keep this exact input",
            request_id="request-durable-1",
        )

    assert interactions[0]["content"]["message"] == "Keep this exact input"
    assert interactions[0]["content"]["profile_eligible"] is False


@pytest.mark.asyncio
async def test_discovery_answer_rejects_request_id_reuse_for_new_content(monkeypatch):
    stored_hashes = {}

    async def persist_interaction(**_kwargs):
        return "interaction-event-1"

    async def emulate_write(statements):
        _query, parameters = statements[0]
        evidence_id = parameters["evidence_id"]
        existing_hash = stored_hashes.setdefault(
            evidence_id,
            parameters["data_hash"],
        )
        if existing_hash != parameters["data_hash"]:
            return [[]]
        return [[{
            "evidence_id": evidence_id,
            "data_hash": existing_hash,
        }]]

    monkeypatch.setattr(discovery, "run_write_batch", emulate_write)
    monkeypatch.setattr(
        discovery.episodic_memory,
        "write_event",
        persist_interaction,
    )

    await discovery._persist_discovery_answer(
        "person-a",
        "session-a",
        3,
        "First answer",
        request_id="request-1234",
    )
    with pytest.raises(ValueError, match="different answer"):
        await discovery._persist_discovery_answer(
            "person-a",
            "session-a",
            3,
            "Changed answer",
            request_id="request-1234",
        )


@pytest.mark.asyncio
async def test_discovery_answer_survives_provider_failure(monkeypatch):
    order = []

    async def persist(*_args, **_kwargs):
        order.append("persist")

    async def delete(*_args):
        order.append("delete")

    class FailingGateway:
        async def generate(self, **_kwargs):
            order.append("provider")
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(discovery, "_persist_discovery_answer", persist)
    monkeypatch.setattr(discovery, "_delete_discovery_answer", delete)
    monkeypatch.setattr(discovery, "gateway", FailingGateway())

    session = {
        "person_id": "person-a",
        "system": "system",
        "messages": [],
        "turn_count": 1,
        "status": "active",
    }
    with pytest.raises(
        discovery.DiscoveryAnswerStoredError,
        match="answer stored",
    ):
        await discovery._send_message_guarded(
            "session-a",
            "This exact answer must survive.",
            session,
        )

    assert order == ["persist", "provider"]
    assert session["messages"] == []


@pytest.mark.asyncio
async def test_discovery_answer_survives_shared_session_commit_failure(monkeypatch):
    order = []

    async def persist(*_args, **_kwargs):
        order.append("persist")

    async def delete(*_args):
        order.append("delete")

    async def fail_session_commit(*_args):
        order.append("session")
        raise ConnectionError("redis unavailable")

    class Gateway:
        async def generate(self, **_kwargs):
            order.append("provider")
            return AIResponse(
                text="What changed as a result?",
                provider="test-provider",
                model="test-model",
            )

    monkeypatch.setattr(discovery, "_persist_discovery_answer", persist)
    monkeypatch.setattr(discovery, "_delete_discovery_answer", delete)
    monkeypatch.setattr(discovery, "_set_session", fail_session_commit)
    monkeypatch.setattr(discovery, "gateway", Gateway())

    session = {
        "person_id": "person-a",
        "system": "system",
        "messages": [{"role": "assistant", "content": "Opening question"}],
        "turn_count": 1,
        "status": "active",
        "ai_usage": [],
    }
    with pytest.raises(
        discovery.DiscoveryAnswerStoredError,
        match="answer stored",
    ):
        await discovery._send_message_guarded(
            "session-a",
            "My durable answer",
            session,
            request_id="request-1234",
        )

    assert order == ["persist", "provider", "session"]
    assert session["turn_count"] == 1
    assert session["messages"] == [
        {"role": "assistant", "content": "Opening question"}
    ]


@pytest.mark.asyncio
async def test_discovery_ambiguous_redis_commit_reports_accepted_status_uncertainty(
    monkeypatch,
):
    session_id = "ambiguous-session"
    deleted = []

    async def persist(*_args, **_kwargs):
        return None

    async def delete(*_args):
        deleted.append(_args)

    async def commit_then_raise(seen_session_id, data, **_kwargs):
        discovery._sessions[seen_session_id] = data
        raise ConnectionError("reply lost after Redis commit")

    class Gateway:
        async def generate(self, **_kwargs):
            return AIResponse(
                text="What changed as a result?",
                provider="test-provider",
                model="test-model",
            )

    session = {
        "person_id": "person-a",
        "system": "system",
        "messages": [{"role": "assistant", "content": "Opening question"}],
        "turn_count": 1,
        "status": "active",
        "ai_usage": [],
    }
    discovery._sessions[session_id] = session
    monkeypatch.setattr(discovery, "_persist_discovery_answer", persist)
    monkeypatch.setattr(discovery, "_delete_discovery_answer", delete)
    monkeypatch.setattr(discovery, "_set_session", commit_then_raise)
    monkeypatch.setattr(discovery, "gateway", Gateway())
    try:
        with pytest.raises(
            discovery.DiscoveryAnswerStoredError,
            match="answer accepted; discovery acceptance status failed",
        ):
            await discovery._send_message_guarded(
                session_id,
                "My durable answer",
                session,
                request_id="request-1234",
            )
        assert deleted == []
        entry = discovery._sessions[session_id]["message_results"]["request-1234"]
        assert entry["accepted"] is True
    finally:
        discovery._sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_brain_query_generation_sends_internal_service_secret(monkeypatch):
    observed = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"result": {"queries": [{"query": "Staff Engineer Pune"}]}}

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            observed["url"] = url
            observed.update(kwargs)
            return Response()

    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "career-secret")
    monkeypatch.setattr(run_scrape.httpx, "AsyncClient", Client)

    queries = await run_scrape._brain_generate_queries({
        "person_id": "person-a",
        "target_title": "Staff Engineer",
    })

    assert queries == ["Staff Engineer Pune"]
    assert observed["headers"] == {
        "X-Brain-Internal-Secret": "career-secret",
    }


@pytest.mark.asyncio
async def test_person_job_batch_guard_covers_actual_database_write(monkeypatch):
    order = []

    @asynccontextmanager
    async def transaction():
        order.append(("transaction_enter", None))
        yield
        order.append(("transaction_exit", None))

    class Connection:
        def transaction(self):
            return transaction()

    @asynccontextmanager
    async def acquire():
        yield Connection()

    class Pool:
        def acquire(self):
            return acquire()

    async def pool():
        return Pool()

    async def upsert(_connection, job):
        order.append(("upsert", job["person_id"]))
        return True

    monkeypatch.setattr(job_storage, "get_pool", pool)
    monkeypatch.setattr(job_storage, "_upsert_job", upsert)

    inserted = await job_storage.upsert_jobs([
        {"person_id": "person-b", "job_key": "job-2"},
        {"person_id": "person-a", "job_key": "job-1"},
    ])

    assert inserted == 2
    assert order == [
        ("transaction_enter", None),
        ("upsert", "person-a"),
        ("upsert", "person-b"),
        ("transaction_exit", None),
    ]
    assert "privacy-erasure-semantic:" in job_storage._UPSERT_JOB_SQL
    assert "privacy_erasure_tombstones" in job_storage._UPSERT_JOB_SQL


@pytest.mark.asyncio
async def test_job_storage_initializes_erasure_barrier_before_job_tables(
    monkeypatch,
):
    statements = []

    class Connection:
        async def execute(self, query, *_args):
            statements.append(" ".join(query.split()))

        async def fetchval(self, _query):
            return 1

    @asynccontextmanager
    async def acquire():
        yield Connection()

    class Pool:
        def acquire(self):
            return acquire()

    async def pool():
        return Pool()

    monkeypatch.setattr(job_storage, "get_pool", pool)

    await job_storage.init_tables()

    assert "CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones" in statements[0]
    discovered_index = next(
        index
        for index, statement in enumerate(statements)
        if "CREATE TABLE IF NOT EXISTS discovered_jobs" in statement
    )
    assert discovered_index > 0


def test_job_storage_normalizes_person_scope_for_write_and_tombstone_hash():
    values = job_storage._job_values({
        "person_id": "  person-a  ",
        "job_key": "job-1",
    })

    assert values[0] == "person-a"
    assert values[-1] == job_storage.person_erasure_hash("person-a")


@pytest.mark.asyncio
async def test_episodic_primitive_locks_and_checks_tombstone(monkeypatch):
    calls = []

    @asynccontextmanager
    async def transaction():
        calls.append("transaction_enter")
        yield
        calls.append("transaction_exit")

    class Connection:
        def transaction(self):
            return transaction()

        async def execute(self, query, *_args):
            if "ADD COLUMN" not in query:
                calls.append("advisory_lock")

        async def fetchval(self, query, *_args):
            assert "privacy_erasure_tombstones" in query
            calls.append("insert_with_tombstone_check")
            return "event-id"

        async def close(self):
            calls.append("close")

    async def connection():
        return Connection()

    monkeypatch.setattr(episodic, "_conn", connection)
    monkeypatch.setattr(episodic, "_source_column_ready", True)

    event_id = await episodic.write_event(
        "person-a",
        "job_saved",
        {"job_id": 1},
    )

    assert event_id == "event-id"
    assert calls == [
        "transaction_enter",
        "advisory_lock",
        "insert_with_tombstone_check",
        "transaction_exit",
        "close",
    ]


@pytest.mark.asyncio
async def test_event_write_holds_shared_person_guard(monkeypatch):
    order = []

    @asynccontextmanager
    async def guarded(person_id):
        order.append(("guard_enter", person_id))
        yield
        order.append(("guard_exit", person_id))

    class Connection:
        async def fetchval(self, *_args):
            order.append(("insert", "event_log"))
            return "event-id"

        async def close(self):
            order.append(("close", "postgres"))

    async def connect(_dsn):
        return Connection()

    async def graph_active(_person_id):
        return None

    import asyncpg

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://unused/test")
    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_ingestion_guard",
        guarded,
    )
    monkeypatch.setattr(
        career_main,
        "_require_graph_person_active",
        graph_active,
    )
    monkeypatch.setattr(asyncpg, "connect", connect)

    result = await career_main.write_event(career_main.EventRequest(
        person_id="person-a",
        operation="update",
        target_type="profile",
        target_id="profile-a",
        source="test",
    ))

    assert result == {"status": "ok", "event_id": "event-id"}
    assert order == [
        ("guard_enter", "person-a"),
        ("insert", "event_log"),
        ("close", "postgres"),
        ("guard_exit", "person-a"),
    ]


@pytest.mark.asyncio
async def test_discovery_message_preserves_ownership_forbidden(monkeypatch):
    async def status(_session_id):
        return {"person_id": "person-b"}

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")

    with pytest.raises(HTTPException) as error:
        await career_main.discovery_message(
            "session-b",
            career_main.DiscoveryMessageRequest(
                message="private answer",
                request_id="discovery-private-1",
            ),
            _request({"X-Person-Id": "person-a"}),
        )

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_application_detail_is_bound_to_authorized_person(monkeypatch):
    from career_dna_service.graph import neo4j_client
    from career_dna_service.graph.queries import application_tracker

    observed = {}

    async def no_ownership(_query, params):
        observed.update(params)
        return []

    async def should_not_load(_application_id):
        raise AssertionError("detail must not load without person ownership")

    async def active(_person_id, **_kwargs):
        return None

    async def durably_active(_person_id):
        return None

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setattr(auth, "ensure_person_not_erased", durably_active)
    monkeypatch.setattr(career_main, "_require_active_person", active)
    monkeypatch.setattr(neo4j_client, "run_query", no_ownership)
    monkeypatch.setattr(
        application_tracker,
        "get_application_detail",
        should_not_load,
    )

    with pytest.raises(HTTPException) as error:
        await career_main.get_application_detail_endpoint(
            "person-a",
            "application-owned-by-someone-else",
            _request({"X-Person-Id": "person-a"}),
        )

    assert error.value.status_code == 404
    assert observed == {
        "person_id": "person-a",
        "application_id": "application-owned-by-someone-else",
    }


@pytest.mark.asyncio
async def test_durable_erasure_lookup_returns_only_tombstoned_people(monkeypatch):
    erased_hash = auth._person_erasure_hash("person-erased")
    observed = {}

    class Connection:
        async def fetch(self, query, hashes):
            observed["query"] = " ".join(query.split())
            observed["hashes"] = hashes
            return [{"subject_id_hash": erased_hash}]

        async def close(self):
            observed["closed"] = True

    async def connect(_dsn):
        return Connection()

    import asyncpg

    monkeypatch.setenv("POSTGRES_DSN", "postgresql://unused/test")
    monkeypatch.setattr(asyncpg, "connect", connect)

    erased = await auth.erased_person_ids([
        "person-active",
        "person-erased",
        "person-erased",
    ])

    assert erased == frozenset({"person-erased"})
    assert "privacy_erasure_tombstones" in observed["query"]
    assert len(observed["hashes"]) == 2
    assert observed["closed"] is True


@pytest.mark.asyncio
async def test_person_read_routes_reject_tombstones_before_loading(monkeypatch):
    async def durably_active(_person_id):
        return None

    async def tombstoned(_person_id, **_kwargs):
        raise HTTPException(
            status_code=410,
            detail="This identity was erased and is no longer available",
        )

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setattr(auth, "ensure_person_not_erased", durably_active)
    monkeypatch.setattr(career_main, "_require_active_person", tombstoned)
    request = _request({"X-Person-Id": "person-a"})
    reads = [
        career_main.get_applications("person-a", request),
        career_main.get_rejections("person-a", request),
        career_main.get_proof_endpoint("person-a", request),
        career_main.get_platforms_endpoint("person-a", request),
        career_main.get_tracker("person-a", request),
        career_main.get_behavioral_consent("person-a", request),
    ]

    for read in reads:
        with pytest.raises(HTTPException) as error:
            await read
        assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_person_read_revalidates_after_backend_fetch(monkeypatch):
    checks = []

    async def durably_active(_person_id):
        return None

    async def active(_person_id, **_kwargs):
        checks.append("active")
        if len(checks) == 2:
            raise HTTPException(
                status_code=410,
                detail="This identity was erased and is no longer available",
            )

    async def load(_person_id):
        return {"applications": [{"id": "must-not-escape"}]}

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setattr(auth, "ensure_person_not_erased", durably_active)
    monkeypatch.setattr(career_main, "_require_active_person", active)
    monkeypatch.setattr(career_main, "get_application_tracker", load)

    with pytest.raises(HTTPException) as error:
        await career_main.get_applications(
            "person-a",
            _request({"X-Person-Id": "person-a"}),
        )

    assert error.value.status_code == 410
    assert checks == ["active", "active"]


@pytest.mark.asyncio
async def test_cross_subject_application_read_is_rejected_before_privacy_lookup(
    monkeypatch,
):
    async def should_not_check(_person_id, **_kwargs):
        raise AssertionError("privacy state must not reveal cross-subject existence")

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setattr(
        career_main,
        "_require_active_person",
        should_not_check,
    )

    with pytest.raises(HTTPException) as error:
        await career_main.get_applications(
            "person-b",
            _request({"X-Person-Id": "person-a"}),
        )

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_authorized_network_request_is_blocked_by_erasure_barrier(
    monkeypatch,
):
    async def tombstoned(_person_id):
        raise HTTPException(
            status_code=410,
            detail="This identity was erased and is no longer available",
        )

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setattr(auth, "ensure_person_not_erased", tombstoned)

    with pytest.raises(HTTPException) as error:
        await auth.authorize_person(
            _request({"X-Person-Id": "person-a"}),
            "person-a",
        )

    assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_referral_search_rejects_owner_without_recruiter_role(monkeypatch):
    async def should_not_search(**_kwargs):
        raise AssertionError("ordinary owners must not search candidate identities")

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    monkeypatch.setattr(referrals, "find_candidates_for_role", should_not_search)

    with pytest.raises(HTTPException) as error:
        await career_main.find_referral_candidates(
            career_main.ReferralJobRequest(
                referrer_person_id="person-a",
                job_title="Staff Engineer",
                company="Example",
                required_skills=["python"],
            ),
            _request({"X-Person-Id": "person-a"}),
        )

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_referral_search_allows_configured_recruiter(monkeypatch):
    async def search(**_kwargs):
        return [{
            "display_name": "Candidate 1",
            "latest_role": "Staff Engineer",
            "skill_matches": 1,
        }]

    monkeypatch.setattr(
        auth,
        "_principal",
        lambda _request, _scope: auth.Principal(
            subject="recruiter-user",
            roles=frozenset({"recruiter"}),
        ),
    )
    monkeypatch.setattr(referrals, "find_candidates_for_role", search)

    result = await career_main.find_referral_candidates(
        career_main.ReferralJobRequest(
            referrer_person_id="recruiter-user",
            job_title="Staff Engineer",
            company="Example",
            required_skills=["python"],
        ),
        _request(),
    )

    assert result["total"] == 1
    assert result["matched_candidates"][0]["display_name"] == "Candidate 1"


@pytest.mark.asyncio
async def test_referral_results_filter_tombstones_and_strip_stable_ids(
    monkeypatch,
):
    observed = {}

    async def query(cypher, params):
        observed["query"] = " ".join(cypher.split())
        observed["params"] = params
        return [
            {
                "internal_person_id": "person-active",
                "latest_role": "Staff Engineer",
                "latest_company": "Example",
                "skill_matches": 2,
                "avg_confidence": 0.9,
            },
            {
                "internal_person_id": "person-erased",
                "latest_role": "Engineer",
                "latest_company": "Old Example",
                "skill_matches": 1,
                "avg_confidence": 0.8,
            },
        ]

    async def erased(_person_ids):
        return frozenset({"person-erased"})

    monkeypatch.setattr(referrals, "run_query", query)
    monkeypatch.setattr(referrals, "erased_person_ids", erased)

    result = await referrals.find_candidates_for_role(
        required_skills=["python"],
        seniority="any",
        location_pref=None,
    )

    assert result == [{
        "latest_role": "Staff Engineer",
        "latest_company": "Example",
        "skill_matches": 2,
        "avg_confidence": 0.9,
        "display_name": "Candidate 1",
    }]
    assert "p.deleted_at IS NULL" in observed["query"]
    assert all("person_id" not in candidate for candidate in result)
    assert all("internal_person_id" not in candidate for candidate in result)


@pytest.mark.asyncio
async def test_internal_referral_search_retains_server_only_candidate_id(
    monkeypatch,
):
    async def query(_cypher, _params):
        return [{
            "internal_person_id": "person-active",
            "latest_role": "Staff Engineer",
            "latest_company": "Example",
            "skill_matches": 2,
            "avg_confidence": 0.9,
        }]

    async def erased(_person_ids):
        return frozenset()

    monkeypatch.setattr(referrals, "run_query", query)
    monkeypatch.setattr(referrals, "erased_person_ids", erased)

    result = await referrals.find_candidates_for_role(
        required_skills=["python"],
        seniority="any",
        location_pref=None,
        include_person_id=True,
    )

    assert result[0]["person_id"] == "person-active"
    assert "internal_person_id" not in result[0]


@pytest.mark.asyncio
async def test_referral_route_requests_ids_only_for_internal_principal(monkeypatch):
    observed = []

    async def authorize(_request):
        return auth.Principal(
            subject="internal",
            roles=frozenset({"internal"}),
            internal=True,
        )

    async def search(**kwargs):
        observed.append(kwargs)
        return []

    monkeypatch.setattr(career_main, "require_recruiter", authorize)
    monkeypatch.setattr(referrals, "find_candidates_for_role", search)

    await career_main.find_referral_candidates(
        career_main.ReferralJobRequest(
            referrer_person_id="brain",
            job_title="Staff Engineer",
            company="Example",
            required_skills=["python"],
        ),
        _request({"X-Brain-Internal-Secret": "service-secret"}),
    )

    assert observed[0]["include_person_id"] is True


@pytest.mark.asyncio
async def test_company_mutation_uses_privileged_route_policy(monkeypatch):
    calls = []

    async def deny(request):
        calls.append(request)
        raise HTTPException(status_code=403, detail="privileged role required")

    monkeypatch.setattr(career_main, "require_privileged", deny)

    with pytest.raises(HTTPException) as error:
        await career_main.create_company(
            career_main.CompanyCreateRequest(name="Private Company"),
            _request({"X-Person-Id": "ordinary-user"}),
        )

    assert error.value.status_code == 403
    assert len(calls) == 1

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "development")
    monkeypatch.setenv("CAREER_DNA_ENV", "development")
    principal = await auth.require_privileged(None)
    assert "development" in principal.roles


@pytest.mark.asyncio
async def test_postgres_tombstone_blocks_event_write():
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 for live PostgreSQL")

    import asyncpg
    from memory.semantic import PersonErasedError, person_erasure_hash
    from career_dna_service.privacy import mediator

    person_id = "career-dna-hardening-erased-person"
    conn = await asyncpg.connect(career_main._asyncpg_dsn())
    try:
        await conn.execute(career_main._CREATE_ERASURE_TOMBSTONES_SQL)
        await conn.execute(
            """
            INSERT INTO privacy_erasure_tombstones (subject_id_hash)
            VALUES ($1)
            ON CONFLICT (subject_id_hash) DO NOTHING
            """,
            person_erasure_hash(person_id),
        )
        with pytest.raises(HTTPException) as error:
            await career_main.write_event(career_main.EventRequest(
                person_id=person_id,
                operation="update",
                target_type="profile",
                target_id="profile-a",
                source="integration-test",
            ))
        assert error.value.status_code == 410

        with pytest.raises(PersonErasedError):
            await episodic.write_event(
                person_id,
                "job_saved",
                {"job_id": 99},
            )

        with pytest.raises(PersonErasedError):
            await mediator.grant_consent(
                person_id,
                "behavioral_profile",
                ["work_style"],
            )

        async with conn.transaction():
            with pytest.raises(PersonErasedError):
                await job_storage._upsert_job(conn, {
                    "person_id": person_id,
                    "job_key": "career-dna-hardening-job",
                    "title": "Blocked Job",
                })

        assert await conn.fetchval(
            "SELECT COUNT(*) FROM episodic_memory WHERE person_id = $1",
            person_id,
        ) == 0
        assert await conn.fetchval(
            "SELECT COUNT(*) FROM consent_records WHERE person_id = $1",
            person_id,
        ) == 0
        assert await conn.fetchval(
            "SELECT COUNT(*) FROM discovered_jobs WHERE person_id = $1",
            person_id,
        ) == 0
    finally:
        await conn.execute(
            "DELETE FROM episodic_memory WHERE person_id = $1",
            person_id,
        )
        await conn.execute(
            "DELETE FROM consent_records WHERE person_id = $1",
            person_id,
        )
        await conn.execute(
            "DELETE FROM discovered_jobs WHERE person_id = $1",
            person_id,
        )
        await conn.execute(
            "DELETE FROM privacy_erasure_tombstones WHERE subject_id_hash = $1",
            person_erasure_hash(person_id),
        )
        await conn.close()
