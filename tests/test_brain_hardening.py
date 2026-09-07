from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace
import uuid

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from authn import SessionConfig, internal_service_headers
import brain_api.auth as auth
import brain_api.audit_log as audit_log
import brain_api.career_dna_client as career_dna_client
import brain_api.main as main
import brain_api.privacy_erasure as privacy_erasure
import brain_api.workspaces as workspaces
from brain_api.coaching import followup, plans, scheduler
from brain_api.models import OrchestratorRequest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_history_and_subscription_outages_are_not_reported_as_empty(monkeypatch):
    from brain_api.billing import store as billing_store
    from brain_api.coaching import memory

    async def unavailable():
        raise OSError("database offline")

    monkeypatch.setattr(memory, "connect", unavailable)
    with pytest.raises(memory.MemoryPersistenceUnavailable):
        await memory.get_history("person-1")
    with pytest.raises(memory.MemoryPersistenceUnavailable):
        await memory.list_sessions("person-1")

    monkeypatch.setattr(billing_store, "connect", unavailable)
    with pytest.raises(billing_store.SubscriptionStoreUnavailable):
        await billing_store.get_status("person-1")


@pytest.mark.asyncio
async def test_followup_outage_is_not_reported_as_missing_preference(monkeypatch):
    async def unavailable():
        raise OSError("database offline")

    monkeypatch.setattr(followup, "connect", unavailable)

    with pytest.raises(followup.FollowupPersistenceUnavailable):
        await followup.get_preference("person-1")


@pytest.mark.asyncio
async def test_checkin_generation_failure_has_no_canned_user_message(monkeypatch):
    async def unavailable(_person_id):
        raise OSError("conversation store offline")

    monkeypatch.setattr(scheduler, "recall_context", unavailable)

    with pytest.raises(scheduler.CheckinGenerationUnavailable):
        await scheduler._generate_checkin("person-1")

    source = (ROOT / "brain_api" / "coaching" / "scheduler.py").read_text(
        encoding="utf-8"
    )
    assert "Quick check-in" not in source


@pytest.mark.asyncio
async def test_checkin_requires_a_saved_pending_action(monkeypatch):
    async def context(_person_id):
        return "Grounded person context"

    async def no_plans(_person_id, *, status):
        assert status == "active"
        return []

    async def unexpected_provider_call(**_kwargs):
        raise AssertionError("provider must not invent a check-in without a plan")

    monkeypatch.setattr(scheduler, "recall_context", context)
    monkeypatch.setattr(plans, "get_all_plans", no_plans)
    monkeypatch.setattr(
        scheduler._client.messages,
        "create",
        unexpected_provider_call,
    )

    with pytest.raises(scheduler.CheckinGenerationUnavailable):
        await scheduler._generate_checkin("person-1")


@pytest.mark.asyncio
async def test_invalid_plan_model_output_is_not_recast_as_static_user_data(monkeypatch):
    async def create(**_kwargs):
        return SimpleNamespace(
            content=[SimpleNamespace(text="The model could not produce JSON.")]
        )

    monkeypatch.setattr(plans._client.messages, "create", create)

    with pytest.raises(plans.PlanGenerationInvalid):
        await plans.generate_plan(
            person_id="person-1",
            message="Build a plan from my conversation",
            conversation_history=[{"role": "user", "content": "My real goal"}],
            career_dna_summary="Grounded Career DNA",
        )


@pytest.mark.asyncio
async def test_incomplete_structured_plan_is_rejected(monkeypatch):
    async def create(**_kwargs):
        return SimpleNamespace(
            content=[SimpleNamespace(text=json.dumps({
                "title": "Grounded plan",
                "horizon": "30 days",
                "summary": "Uses the supplied goal.",
                "action_points": [],
            }))]
        )

    monkeypatch.setattr(plans._client.messages, "create", create)

    with pytest.raises(plans.PlanGenerationInvalid):
        await plans.generate_plan(
            person_id="person-1",
            message="Build a plan from my conversation",
            conversation_history=[{"role": "user", "content": "My real goal"}],
            career_dna_summary="Grounded Career DNA",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "error_code"),
    [
        ("outbox", "followup_store_unavailable"),
        ("preference", "followup_store_unavailable"),
        ("preview", "checkin_generation_unavailable"),
    ],
)
async def test_followup_routes_return_retryable_errors(
    monkeypatch, route, error_code
):
    from brain_api.coaching import db as coaching_db

    async def authorized(*_args, **_kwargs):
        return None

    async def unavailable(*_args, **_kwargs):
        if route == "preference":
            raise followup.FollowupPersistenceUnavailable("offline")
        if route == "preview":
            raise scheduler.CheckinGenerationUnavailable("offline")
        raise OSError("database offline")

    monkeypatch.setattr(main, "_require_person_owner", authorized)
    if route == "outbox":
        monkeypatch.setattr(coaching_db, "connect", unavailable)
        call = main.brain_followup_outbox("person-1", _request())
    elif route == "preference":
        monkeypatch.setattr(followup, "get_preference", unavailable)
        call = main.followup_get("person-1", _request())
    else:
        monkeypatch.setattr(scheduler, "_generate_checkin", unavailable)
        call = main.followup_preview("person-1", _request())

    with pytest.raises(HTTPException) as error:
        await call

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": error_code,
        "message": (
            "A grounded check-in could not be generated. Please retry."
            if route == "preview"
            else (
                "Your recent check-ins could not be loaded. Please retry."
                if route == "outbox"
                else "Your follow-up settings could not be loaded. Please retry."
            )
        ),
        "retryable": True,
    }


@pytest.mark.asyncio
async def test_missing_subscription_row_is_the_only_free_fallback(monkeypatch):
    from brain_api.billing import store as billing_store

    class Connection:
        async def fetchrow(self, *_args):
            return None

        async def close(self):
            return None

    async def connect():
        return Connection()

    monkeypatch.setattr(billing_store, "connect", connect)
    assert await billing_store.get_status("person-1") == {
        "plan": "free",
        "status": "none",
    }


@pytest.fixture(autouse=True)
def _active_person_by_default(monkeypatch):
    async def active(_person_id: str) -> bool:
        return False

    monkeypatch.setattr(privacy_erasure, "person_is_erased", active)


def _request(headers: dict[str, str] | None = None, *, method: str = "POST") -> Request:
    raw_headers = [
        (name.lower().encode(), value.encode())
        for name, value in (headers or {}).items()
    ]
    return Request({
        "type": "http",
        "method": method,
        "path": "/brain/invoke",
        "headers": raw_headers,
    })


def _orchestrator_request(person_id: str = "person-1") -> OrchestratorRequest:
    return OrchestratorRequest(
        user_id=person_id,
        surface="web_app",
        brain="candidate",
        request_type="mentor_session",
        payload={"message": "Help me prepare"},
    )


@pytest.mark.asyncio
async def test_brain_invoke_endpoint_rejects_user_id_impersonation(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "service-secret")

    async def trusted_core(_request):
        raise AssertionError("orchestrator must not run for an impersonated subject")

    monkeypatch.setattr(main, "invoke", trusted_core)

    with pytest.raises(HTTPException) as error:
        await main.invoke_endpoint(
            _orchestrator_request("victim"),
            _request({"X-Person-Id": "attacker"}),
        )

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_brain_invoke_endpoint_allows_explicit_internal_service(monkeypatch):
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "service-secret")
    expected = object()

    async def trusted_core(request):
        assert request.user_id == "person-1"
        return expected

    monkeypatch.setattr(main, "invoke", trusted_core)

    response = await main.invoke_endpoint(
        _orchestrator_request(),
        _request({"X-Brain-Internal-Secret": "service-secret"}),
    )

    assert response is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "expected_status"),
    [
        ({}, 401),
        ({"X-Person-Id": "attacker"}, 403),
    ],
)
async def test_candidate_route_rejects_unauthorized_or_cross_subject_before_core(
    monkeypatch,
    headers,
    expected_status,
):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)
    core_calls = []

    async def trusted_core(request):
        core_calls.append(request)
        raise AssertionError("unauthorized candidate request reached trusted core")

    monkeypatch.setattr(main, "invoke", trusted_core)

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://brain.test",
    ) as client:
        response = await client.get(
            "/candidate/archetype/victim",
            headers=headers,
        )

    assert response.status_code == expected_status
    assert core_calls == []


@pytest.mark.asyncio
async def test_candidate_route_allows_owner_and_checks_erasure_before_and_after(
    monkeypatch,
):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)
    erasure_checks = []
    core_calls = []

    async def active(person_id):
        erasure_checks.append(person_id)
        return False

    async def trusted_core(request):
        core_calls.append(request.user_id)
        return SimpleNamespace(
            result={
                "archetype": "Architect",
                "archetype_description": "Builds durable systems",
                "dominant_traits": ["structured"],
                "work_style_summary": "Evidence-led",
            },
        )

    monkeypatch.setattr(privacy_erasure, "person_is_erased", active)
    monkeypatch.setattr(main, "invoke", trusted_core)

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://brain.test",
    ) as client:
        response = await client.get(
            "/candidate/archetype/person-1",
            headers={"X-Person-Id": "person-1"},
        )

    assert response.status_code == 200
    assert response.json()["archetype"] == "Architect"
    assert core_calls == ["person-1"]
    assert erasure_checks == ["person-1", "person-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("erasure_states", "expected_read_calls"),
    [
        ([True], 0),
        ([False, True], 1),
    ],
)
async def test_tombstoned_history_is_never_returned(
    monkeypatch,
    erasure_states,
    expected_read_calls,
):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)
    states = iter(erasure_states)
    read_calls = []

    async def erased(person_id):
        assert person_id == "person-1"
        return next(states)

    async def get_history(person_id, *, session_id=None):
        read_calls.append((person_id, session_id))
        return [{"role": "user", "text": "private retained data"}]

    monkeypatch.setattr(privacy_erasure, "person_is_erased", erased)
    monkeypatch.setattr("brain_api.coaching.memory.get_history", get_history)

    with pytest.raises(HTTPException) as error:
        await main.brain_history(
            "person-1",
            _request({"X-Person-Id": "person-1"}, method="GET"),
        )

    assert error.value.status_code == 410
    assert len(read_calls) == expected_read_calls


@pytest.mark.asyncio
async def test_authorized_owner_can_read_history(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)

    async def get_history(person_id, *, session_id=None):
        return [{"person_id": person_id, "session_id": session_id}]

    monkeypatch.setattr("brain_api.coaching.memory.get_history", get_history)

    response = await main.brain_history(
        "person-1",
        _request({"X-Person-Id": "person-1"}, method="GET"),
        session_id="session-1",
    )

    assert response == {
        "person_id": "person-1",
        "turns": [{"person_id": "person-1", "session_id": "session-1"}],
    }


@pytest.mark.asyncio
async def test_recruiter_routes_require_configured_privileged_role(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)
    monkeypatch.setenv("BRAIN_PRIVILEGED_ROLES", "talent_partner")
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://brain.test",
    ) as client:
        anonymous = await client.get("/recruiter/jds")

        async def candidate_principal(_request):
            return auth.Principal(
                subject="candidate-1",
                roles=frozenset({"candidate"}),
            )

        monkeypatch.setattr(auth, "current_principal", candidate_principal)
        candidate = await client.get("/recruiter/jds")

        async def recruiter_principal(_request):
            return auth.Principal(
                subject="recruiter-1",
                roles=frozenset({"talent_partner"}),
            )

        monkeypatch.setattr(auth, "current_principal", recruiter_principal)
        recruiter = await client.get("/recruiter/jds")

    assert anonymous.status_code == 401
    assert candidate.status_code == 403
    assert recruiter.status_code == 200
    assert "jds" in recruiter.json()


@pytest.mark.asyncio
async def test_recruiter_cors_preflight_is_not_role_gated():
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://brain.test",
    ) as client:
        response = await client.options(
            "/recruiter/jds",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == (
        "http://localhost:3000"
    )


@pytest.mark.asyncio
async def test_production_readiness_accepts_google_session_authentication(
    monkeypatch,
):
    from brain_api.storage import registry

    async def dependencies():
        return {"postgres": True, "redis": True}

    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(main, "google_auth_configured", lambda: True)
    monkeypatch.setattr(
        main,
        "auth_session_config",
        SessionConfig(
            secret="production-session-" + ("x" * 48),
            cookie_name="production_session",
            ttl_seconds=3600,
            secure_cookie=True,
            required=True,
        ),
    )
    monkeypatch.setattr(main.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(main, "_runtime_dependency_readiness", dependencies)
    monkeypatch.setattr(
        registry,
        "get_storage",
        lambda: SimpleNamespace(configured=lambda: True),
    )

    response = await main.readiness()

    assert response["status"] == "ready"
    assert response["authentication_configured"] is True
    assert response["google_session_authentication_configured"] is True
    assert response["google_session_authentication_ready"] is True
    assert response["oidc_authentication_configured"] is False


@pytest.mark.asyncio
async def test_production_readiness_rejects_insecure_google_session_policy(
    monkeypatch,
):
    from brain_api.storage import registry

    async def dependencies():
        return {"postgres": True, "redis": True}

    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "service-secret")
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(main, "google_auth_configured", lambda: True)
    monkeypatch.setattr(
        main,
        "auth_session_config",
        SessionConfig(
            secret="production-session-" + ("x" * 48),
            cookie_name="production_session",
            ttl_seconds=3600,
            secure_cookie=False,
            required=True,
        ),
    )
    monkeypatch.setattr(main.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(main, "_runtime_dependency_readiness", dependencies)
    monkeypatch.setattr(
        registry,
        "get_storage",
        lambda: SimpleNamespace(configured=lambda: True),
    )

    response = await main.readiness()

    assert response.status_code == 503
    assert b'"google_session_authentication_ready":false' in response.body


@pytest.mark.asyncio
async def test_internal_service_can_call_recruiter_route(monkeypatch):
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "service-secret")
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://brain.test",
    ) as client:
        response = await client.get(
            "/recruiter/jds",
            headers={"X-Brain-Internal-Secret": "service-secret"},
        )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_legacy_internal_service_token_reaches_recruiter_route(monkeypatch):
    config = SessionConfig(
        secret="legacy-service-session-" + ("x" * 48),
        cookie_name="legacy_service_session",
        ttl_seconds=3600,
        required=True,
        secure_cookie=True,
    )
    monkeypatch.setattr(auth, "SESSION_CONFIG", config)
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "")
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://brain.test",
    ) as client:
        response = await client.get(
            "/recruiter/jds",
            headers=internal_service_headers(config),
        )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_internal_career_service_can_score_candidate_jobs(monkeypatch):
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "service-secret")

    async def invoke(_request):
        return SimpleNamespace(
            result={},
            warnings=[],
            trace_id="internal-score-trace",
        )

    monkeypatch.setattr(main, "invoke", invoke)
    monkeypatch.setattr(
        main,
        "job_match_response",
        lambda job, _output, trace_id=None: {
            **job,
            "overall_score": 81,
            "trace_id": trace_id,
        },
    )

    response = await main.match_jobs_batch(
        main.JobMatchBatchRequest(
            person_id="person-1",
            career_dna_summary="Python platform engineer",
            jobs=[{
                "job_title": "Platform Engineer",
                "company": "Acme",
                "job_description": "Build Python services",
                "url": "https://jobs.example.test/1",
            }],
        ),
        _request({"X-Brain-Internal-Secret": "service-secret"}),
    )

    assert response["person_id"] == "person-1"
    assert response["scored_jobs"][0]["overall_score"] == 81
    assert response["scored_jobs"][0]["trace_id"] == "internal-score-trace"


@pytest.mark.asyncio
async def test_career_narrative_forwards_internal_service_secret(monkeypatch):
    observed = {}

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"narrative": "Canonical narrative"}

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, *, headers):
            observed.update(url=url, headers=headers)
            return Response()

    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "career-secret")
    monkeypatch.setattr(career_dna_client.httpx, "AsyncClient", Client)

    result = await career_dna_client.get_narrative("person/1")

    assert result == "Canonical narrative"
    assert observed["headers"] == {
        "X-Brain-Internal-Secret": "career-secret",
    }
    # The Brain asks for prose: this narrative becomes a prompt the coach has
    # to read, not a record it stores. The lossless default stays for the voice
    # service, which calls the endpoint itself.
    assert observed["url"].startswith(
        "http://career_dna_service:8001/career-dna/narrative/person%2F1"
    )
    assert "lossless=false" in observed["url"]


@pytest.mark.asyncio
async def test_voice_session_end_derives_omitted_user_from_principal(monkeypatch):
    forwarded = []

    async def forward(path, payload):
        forwarded.append((path, payload))
        return {"status": "ok"}

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(main, "_forward_voice_session", forward)

    response = await main.voice_session_end(
        main.VoiceSessionEndRequest(session_token="opaque-token"),
        _request({"X-Person-Id": "person-1"}),
    )

    assert response == {"status": "ok"}
    assert forwarded == [(
        "/voice/session/end",
        {"user_id": "person-1", "session_token": "opaque-token"},
    )]


@pytest.mark.asyncio
async def test_voice_session_end_rejects_explicit_user_impersonation(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)

    with pytest.raises(HTTPException) as error:
        await main.voice_session_end(
            main.VoiceSessionEndRequest(
                user_id="victim",
                session_token="opaque-token",
            ),
            _request({"X-Person-Id": "attacker"}),
        )

    assert error.value.status_code == 403


class _AuditConnection:
    def __init__(self, *, erased: bool):
        self.erased = erased
        self.events = []
        self.closed = False

    @asynccontextmanager
    async def transaction(self):
        self.events.append("transaction")
        yield

    async def execute(self, sql, *_args):
        if "pg_advisory_xact_lock" in sql:
            self.events.append("lock")
        elif "INSERT INTO event_log" in sql:
            self.events.append("insert")
        return None

    async def fetchval(self, sql, *_args):
        assert "privacy_erasure_tombstones" in sql
        self.events.append("tombstone")
        return self.erased

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("erased", "expected", "expected_events"),
    [
        (False, True, ["transaction", "lock", "tombstone", "insert"]),
        (True, False, ["transaction", "lock", "tombstone"]),
    ],
)
async def test_audit_write_uses_person_erasure_guard(
    monkeypatch,
    erased,
    expected,
    expected_events,
):
    connection = _AuditConnection(erased=erased)

    async def connect():
        return connection

    monkeypatch.setattr(audit_log, "connect", connect)

    result = await audit_log.record(
        person_id="person-1",
        operation="consent_changed",
        target_type="consent",
        target_id="mentor_session",
    )

    assert result is expected
    assert connection.events == expected_events
    assert connection.closed is True


@pytest.mark.asyncio
async def test_deletion_retry_does_not_recreate_person_audit_data(monkeypatch):
    connection = _AuditConnection(erased=True)
    erasure_events = []

    class Storage:
        def configured(self):
            return False

    async def connect():
        return connection

    async def mark(name):
        erasure_events.append(name)

    async def erase_person(_person_id):
        erasure_events.append("career-delete")
        return {"status": "deleted"}

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(audit_log, "connect", connect)
    monkeypatch.setattr(
        "brain_api.career_dna_client.begin_erasure",
        lambda _person_id: mark("barrier"),
    )
    monkeypatch.setattr(
        "brain_api.entitlements.usage.erase_person_data",
        lambda _person_id: mark("redis"),
    )
    monkeypatch.setattr("brain_api.storage.registry.get_storage", lambda: Storage())
    monkeypatch.setattr(
        "brain_api.storage.documents.list_documents",
        lambda _person_id: _async_value([]),
    )
    monkeypatch.setattr(
        "brain_api.career_dna_client.erase_person",
        erase_person,
    )

    response = await main.delete_user(
        "person-1",
        _request({"X-Person-Id": "person-1"}),
    )

    # The identity is kept and marked deactivated; the Career DNA and
    # uploaded files are what get deleted.
    assert response["status"] == "deactivated"
    assert connection.events == ["transaction", "lock", "tombstone"]
    assert "insert" not in connection.events
    assert erasure_events == ["barrier", "redis", "career-delete"]


@pytest.mark.asyncio
async def test_erasure_revokes_redis_before_object_deletion(monkeypatch):
    events = []

    class Storage:
        def configured(self):
            return True

        def delete_prefixes(self, *, prefixes):
            events.append("storage")
            return len(prefixes)

    async def mark(name):
        events.append(name)

    async def erase_person(_person_id):
        events.append("career-delete")
        return {"status": "deleted"}

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.audit_log.record", lambda **_kwargs: mark("audit"))
    monkeypatch.setattr(
        "brain_api.career_dna_client.begin_erasure",
        lambda _person_id: mark("barrier"),
    )
    monkeypatch.setattr(
        "brain_api.entitlements.usage.erase_person_data",
        lambda _person_id: mark("redis"),
    )
    monkeypatch.setattr("brain_api.storage.registry.get_storage", lambda: Storage())
    monkeypatch.setattr(
        "brain_api.storage.documents.list_documents",
        lambda _person_id: mark("documents") or [],
    )
    monkeypatch.setattr(
        "brain_api.storage.deletion.enqueue_final_sweep",
        lambda **_kwargs: mark("sweep"),
    )
    monkeypatch.setattr(
        "brain_api.career_dna_client.erase_person",
        erase_person,
    )

    response = await main.delete_user(
        "person-1",
        _request({"X-Person-Id": "person-1"}),
    )

    # The identity is kept and marked deactivated; the Career DNA and
    # uploaded files are what get deleted.
    assert response["status"] == "deactivated"
    assert events.index("barrier") < events.index("redis") < events.index("storage")


@pytest.mark.asyncio
async def test_account_erasure_purges_process_local_workspaces(monkeypatch):
    person_id = "workspace-erasure-person"
    workspace_id = "workspace-private"
    workspaces._workspaces[workspace_id] = {
        "workspace_id": workspace_id,
        "user_id": person_id,
        "context": {"private": "offer details"},
    }

    class Storage:
        def configured(self):
            return False

    async def noop(*_args, **_kwargs):
        return None

    async def erase_person(_person_id):
        return {"status": "deleted"}

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.audit_log.record", noop)
    monkeypatch.setattr("brain_api.career_dna_client.begin_erasure", noop)
    monkeypatch.setattr(
        "brain_api.entitlements.usage.erase_person_data",
        noop,
    )
    monkeypatch.setattr("brain_api.storage.registry.get_storage", lambda: Storage())
    monkeypatch.setattr(
        "brain_api.storage.documents.list_documents",
        lambda _person_id: _async_value([]),
    )
    monkeypatch.setattr(
        "brain_api.career_dna_client.erase_person",
        erase_person,
    )

    try:
        response = await main.delete_user(
            person_id,
            _request({"X-Person-Id": person_id}),
        )
        assert response["workspaces_removed"] == 1
        assert workspace_id not in workspaces._workspaces
    finally:
        workspaces._workspaces.pop(workspace_id, None)


@pytest.mark.asyncio
async def test_workspace_create_rolls_back_store_after_erasure_race(monkeypatch):
    person_id = "workspace-race-person"
    workspace_id = "workspace-race"

    async def owner(_request, _person_id):
        return person_id

    async def create(req):
        workspaces._workspaces[workspace_id] = {
            "workspace_id": workspace_id,
            "user_id": req.user_id,
            "context": {"private": "interview notes"},
        }
        return {"workspace_id": workspace_id}

    async def erased(_request, _person_id):
        raise HTTPException(status_code=410, detail="account has been erased")

    monkeypatch.setattr(main, "_require_network_person_owner", owner)
    monkeypatch.setattr(main, "create_workspace", create)
    monkeypatch.setattr(main, "_finish_person_read", erased)

    try:
        with pytest.raises(HTTPException) as error:
            await main.workspace_create(
                main.WorkspaceCreateRequest(
                    workspace_type="interview_war_room",
                    user_id=person_id,
                ),
                _request({"X-Person-Id": person_id}),
            )
        assert error.value.status_code == 410
        assert workspace_id not in workspaces._workspaces
    finally:
        workspaces._workspaces.pop(workspace_id, None)


class _PlanConnection:
    def __init__(self, *, erased: bool = False, row=None):
        self.erased = erased
        self.row = row
        self.closed = False

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, *_args):
        return None

    async def fetchval(self, *_args):
        return self.erased

    async def fetchrow(self, *_args):
        return self.row

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_save_plan_distinguishes_erased_subject(monkeypatch):
    connection = _PlanConnection(erased=True)

    async def connect():
        return connection

    async def denied(_connection, _person_id):
        return False

    monkeypatch.setattr(plans, "connect", connect)
    monkeypatch.setattr(plans, "person_write_allowed", denied)

    with pytest.raises(plans.ErasedPlanSubject):
        await plans.save_plan("person-1", {"title": "Plan"})

    assert connection.closed is True


@pytest.mark.asyncio
async def test_save_plan_never_returns_null_identifier(monkeypatch):
    connection = _PlanConnection(row=None)

    async def connect():
        return connection

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(plans, "connect", connect)
    monkeypatch.setattr(plans, "person_write_allowed", allowed)

    with pytest.raises(plans.PlanPersistenceUnavailable):
        await plans.save_plan("person-1", {"title": "Plan"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (plans.ErasedPlanSubject("erased"), 410),
        (plans.PlanPersistenceUnavailable("offline"), 503),
    ],
)
async def test_plan_generate_maps_persistence_failures(
    monkeypatch,
    failure,
    expected_status,
):
    async def noop(*_args, **_kwargs):
        return None

    async def generate_plan(**_kwargs):
        return {"title": "Plan", "horizon": "30 days"}

    async def save_plan(*_args, **_kwargs):
        raise failure

    async def no_replay(*_args, **_kwargs):
        return None

    async def run_once(*, operation, **_kwargs):
        from brain_api.coaching.idempotency import (
            CoachingOperationUnavailable,
            CoachingRequestConflict,
            ErasedCoachingSubject,
        )

        try:
            return await operation()
        except (CoachingRequestConflict, ErasedCoachingSubject):
            raise
        except Exception as exc:
            raise CoachingOperationUnavailable("operation failed") from exc

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", noop)
    monkeypatch.setattr("brain_api.coaching.memory.recall_context", noop)
    monkeypatch.setattr("brain_api.coaching.plans.generate_plan", generate_plan)
    monkeypatch.setattr("brain_api.coaching.plans.save_plan", save_plan)
    monkeypatch.setattr("brain_api.coaching.plans.get_plan_for_request", no_replay)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)

    with pytest.raises(HTTPException) as error:
        await main.plan_generate(
            main.PlanGenerateRequest(
                user_id="person-1",
                message="Create a plan",
                request_id="request-1234",
            ),
            _request({"X-Person-Id": "person-1"}),
        )

    assert error.value.status_code == expected_status


@pytest.mark.asyncio
async def test_brain_chat_preserves_service_error_when_quota_release_fails(
    monkeypatch,
):
    from brain_api.coaching.idempotency import CoachingOperationUnavailable

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def unavailable(**_kwargs):
        raise CoachingOperationUnavailable("operation failed") from RuntimeError(
            "provider offline"
        )

    async def release_failed(*_args, **_kwargs):
        raise RuntimeError("redis offline")

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(
        "brain_api.coaching.idempotency.run_once",
        unavailable,
    )
    monkeypatch.setattr(
        "brain_api.entitlements.usage.release_consumption",
        release_failed,
    )

    with pytest.raises(HTTPException) as error:
        await main.brain_chat(
            main.ChatRequest(
                user_id="person-1",
                message="Help me plan my next move",
                request_id="request-1234",
            ),
            _request({"X-Person-Id": "person-1"}),
        )

    assert error.value.status_code == 503
    assert error.value.detail["error"] == "chat_unavailable"


class _SchedulerConnection:
    def __init__(self):
        self.commits = 0
        self.in_transaction = False
        self.outbox_status = None
        self.closed = False
        self.due_at = datetime(2026, 7, 25, tzinfo=timezone.utc)

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        try:
            yield
        except Exception:
            raise
        else:
            self.commits += 1
        finally:
            self.in_transaction = False

    async def fetch(self, _sql):
        return [{"person_id": "person-1"}]

    async def fetchrow(self, sql, *_args):
        if "FROM followup_preferences" in sql:
            return {
                "person_id": "person-1",
                "channel": "whatsapp",
                "frequency": "weekly",
                "whatsapp_number": "+911234567890",
                "next_due_at": self.due_at,
            }
        if "INSERT INTO followup_outbox" in sql:
            assert self.in_transaction
            self.outbox_status = "dispatching"
            return {"id": "00000000-0000-0000-0000-000000000001"}
        raise AssertionError(sql)

    async def fetchval(self, sql, *_args):
        if "SELECT status FROM followup_outbox" in sql:
            return self.outbox_status
        raise AssertionError(sql)

    async def execute(self, sql, *_args):
        if "UPDATE followup_outbox" in sql:
            self.outbox_status = "sent"
        return None

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_followup_outbox_claim_commits_before_provider_send(monkeypatch):
    connection = _SchedulerConnection()

    class Provider:
        async def send(self, *, to, body):
            assert connection.commits >= 1
            assert connection.in_transaction is True
            assert connection.outbox_status == "dispatching"
            assert to == "+911234567890"
            assert body == "Durable check-in"
            return SimpleNamespace(ok=True, detail=None)

    async def connect():
        return connection

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(scheduler, "connect", connect)
    monkeypatch.setattr(scheduler, "person_write_allowed", allowed)
    monkeypatch.setattr(
        scheduler,
        "_generate_checkin",
        lambda _person_id: _async_value("Durable check-in"),
    )
    monkeypatch.setattr(scheduler, "get_messaging_provider", Provider)

    result = await scheduler.run_due_followups()

    assert result == {"processed": 1, "sent": 1, "queued": 0, "failed": 0}
    assert connection.outbox_status == "sent"
    assert connection.commits == 2
    assert connection.closed is True


async def _async_value(value):
    return value


def test_migration_quarantines_before_creating_unique_payment_indexes():
    migration = (
        ROOT / "infra" / "postgres" / "migrations" / "009_brain_hardening.sql"
    ).read_text(encoding="utf-8")

    assert "followup_outbox_delivery_uidx" in migration
    assert "payment_activation_conflicts" in migration
    assert migration.index("status = 'payment_review'") < migration.index(
        "subscriptions_razorpay_order_uidx"
    )
    assert migration.index("DELETE FROM payment_activations") < migration.index(
        "payment_activations_order_uidx"
    )
    assert migration.count("HAVING COUNT(*) > 1") >= 6


@pytest.mark.asyncio
async def test_migration_hardens_dirty_legacy_database():
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run live migration tests")

    import asyncpg

    connection = await asyncpg.connect(
        host=os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.environ.get("POSTGRES_PORT", "5435")),
        user=os.environ.get("POSTGRES_USER", "brain"),
        password=os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
        database=os.environ.get("POSTGRES_DB", "brain"),
    )
    transaction = connection.transaction()
    await transaction.start()
    try:
        schema = f"brain_hardening_{uuid.uuid4().hex}"
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        await connection.execute(f'SET LOCAL search_path TO "{schema}", public')
        await connection.execute(
            """
            CREATE TABLE followup_outbox (
                id UUID PRIMARY KEY,
                person_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                body TEXT NOT NULL,
                status TEXT NOT NULL,
                scheduled_for TIMESTAMPTZ NOT NULL,
                sent_at TIMESTAMPTZ,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE subscriptions (
                person_id TEXT PRIMARY KEY,
                plan TEXT NOT NULL,
                status TEXT NOT NULL,
                razorpay_order_id TEXT,
                razorpay_payment_id TEXT,
                amount_paise INTEGER,
                currency TEXT,
                started_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE payment_activations (
                id UUID PRIMARY KEY,
                subject_id_hash TEXT NOT NULL,
                plan TEXT NOT NULL,
                razorpay_order_id TEXT,
                razorpay_payment_id TEXT,
                amount_paise INTEGER NOT NULL,
                currency TEXT NOT NULL,
                activated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        await connection.execute(
            """
            INSERT INTO followup_outbox (
                id, person_id, channel, body, status, scheduled_for
            ) VALUES
              ('00000000-0000-0000-0000-000000000001','p1','webapp','a','pending',NOW()),
              ('00000000-0000-0000-0000-000000000002','p2','webapp','b','pending',NOW());
            INSERT INTO subscriptions (
                person_id, plan, status, razorpay_order_id,
                razorpay_payment_id, amount_paise, currency
            ) VALUES
              ('p1','starter','active','order-duplicate','payment-1',29900,'INR'),
              ('p2','starter','active','order-duplicate','payment-2',29900,'INR'),
              ('p3','starter','active','order-3','payment-3',29900,'INR');
            INSERT INTO payment_activations (
                id, subject_id_hash, plan, razorpay_order_id,
                razorpay_payment_id, amount_paise, currency
            ) VALUES
              ('10000000-0000-0000-0000-000000000001','hash-1','starter','order-a','payment-duplicate',29900,'INR'),
              ('10000000-0000-0000-0000-000000000002','hash-2','starter','order-b','payment-duplicate',29900,'INR'),
              ('10000000-0000-0000-0000-000000000003','hash-3','starter','order-c','payment-c',29900,'INR');
            """
        )
        migration = (
            ROOT / "infra" / "postgres" / "migrations" / "009_brain_hardening.sql"
        ).read_text(encoding="utf-8")
        await connection.execute(migration)

        assert await connection.fetchval(
            "SELECT COUNT(*) FROM subscriptions WHERE status='payment_review'"
        ) == 2
        assert await connection.fetchval(
            "SELECT COUNT(*) FROM payment_activation_conflicts"
        ) == 2
        assert await connection.fetchval(
            "SELECT COUNT(*) FROM payment_activations"
        ) == 1
        assert await connection.fetchval(
            "SELECT COUNT(DISTINCT delivery_key) FROM followup_outbox"
        ) == 2

        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                """
                INSERT INTO subscriptions (
                    person_id, plan, status, razorpay_order_id
                ) VALUES ('p4','starter','active','order-3')
                """
            )
    finally:
        await transaction.rollback()
        await connection.close()
