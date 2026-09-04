from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from authn import AuthenticatedUser
from brain_api import auth as brain_auth
import brain_api.main as brain_main
from brain_api.coaching import memory as coaching_memory
from career_dna_service.privacy import auth as career_auth
import career_dna_service.main as career_main


def _request(person_id: str) -> Request:
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/protected",
            "raw_path": b"/protected",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 443),
        }
    )
    request.state.auth_user = AuthenticatedUser(
        subject="google-subject",
        person_id=person_id,
        email="candidate@example.test",
        name="Candidate",
    )
    return request


def _brain_route_cases():
    return [
        (
            "set-profile",
            lambda request: brain_main.brain_set_profile(
                brain_main.ProfileRequest(
                    user_id="victim-person",
                    summary="private summary",
                ),
                request,
            ),
        ),
        (
            "get-profile",
            lambda request: brain_main.brain_get_profile("victim-person", request),
        ),
        (
            "evidence",
            lambda request: brain_main.get_evidence("victim-person", request),
        ),
        (
            "future-career",
            lambda request: brain_main.future_career(
                brain_main.FutureCareerRequest(
                    person_id="victim-person",
                    current_role="Engineer",
                ),
                request,
            ),
        ),
        (
            "market-intelligence",
            lambda request: brain_main.market_intelligence(
                brain_main.MarketIntelRequest(
                    person_id="victim-person",
                    role="Engineer",
                ),
                request,
            ),
        ),
        (
            "recruiter-view",
            lambda request: brain_main.candidate_recruiter_view(
                "victim-person",
                request,
            ),
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("_name", "invoke_route"),
    _brain_route_cases(),
    ids=[case[0] for case in _brain_route_cases()],
)
async def test_ported_brain_routes_reject_cross_account_access(
    monkeypatch,
    _name,
    invoke_route,
):
    del _name
    monkeypatch.setattr(brain_auth, "_google_session_allowed", lambda: True)

    with pytest.raises(HTTPException) as error:
        await invoke_route(_request("attacker-person"))

    assert error.value.status_code == 403
    assert error.value.detail == "resource belongs to another user"


@pytest.mark.asyncio
async def test_phase1_route_rejects_cross_account_write(monkeypatch):
    monkeypatch.setattr(career_auth, "_google_session_allowed", lambda: True)

    with pytest.raises(HTTPException) as error:
        await career_main.ingest_phase1_endpoint(
            career_main.Phase1Request(
                person_id="victim-person",
                salary_target=25,
            ),
            _request("attacker-person"),
        )

    assert error.value.status_code == 403
    assert error.value.detail == "resource belongs to another user"


@pytest.mark.asyncio
async def test_discovery_redo_rejects_cross_account_session(monkeypatch):
    async def status(_session_id):
        return {"person_id": "victim-person"}

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setattr(career_auth, "_google_session_allowed", lambda: True)

    with pytest.raises(HTTPException) as error:
        await career_main.discovery_redo(
            "victim-session",
            _request("attacker-person"),
        )

    assert error.value.status_code == 403
    assert error.value.detail == "resource belongs to another user"


@pytest.mark.asyncio
async def test_active_discovery_recovery_rejects_cross_account_owner(monkeypatch):
    recovery_called = False

    async def recover(*_args, **_kwargs):
        nonlocal recovery_called
        recovery_called = True
        return None

    monkeypatch.setattr(career_auth, "_google_session_allowed", lambda: True)
    monkeypatch.setattr(career_main, "get_current_discovery_session", recover)

    with pytest.raises(HTTPException) as error:
        await career_main.active_discovery_session(
            "victim-person",
            _request("attacker-person"),
            session_id_hint="victim-session",
        )

    assert error.value.status_code == 403
    assert error.value.detail == "resource belongs to another user"
    assert recovery_called is False


@pytest.mark.asyncio
async def test_active_discovery_recovery_uses_postgres_erasure_barrier(monkeypatch):
    checks = []

    async def authorize(_request, _person_id):
        return None

    async def reconcile():
        checks.append("reconcile")

    async def not_erased(person_id):
        checks.append(("not_erased", person_id))

    async def recover(
        person_id,
        *,
        session_id_hint=None,
        request_id_hint=None,
    ):
        checks.append((
            "recover",
            person_id,
            session_id_hint,
            request_id_hint,
        ))
        return {
            "session_id": "owned-session",
            "person_id": person_id,
            "messages": [],
        }

    async def graph_check(*_args, **_kwargs):
        raise AssertionError("Redis recovery must not preflight Neo4j")

    monkeypatch.setattr(career_main, "authorize_person", authorize)
    monkeypatch.setattr(career_main, "_ensure_legacy_erasure_reconciliation", reconcile)
    monkeypatch.setattr(career_main, "ensure_person_not_erased", not_erased)
    monkeypatch.setattr(career_main, "get_current_discovery_session", recover)
    monkeypatch.setattr(career_main, "_require_graph_person_active", graph_check)

    result = await career_main.active_discovery_session(
        "owner-person",
        session_id_hint="browser-hint",
        request_id_hint="voice-request-id",
    )

    assert result["active"] is True
    assert result["session"]["session_id"] == "owned-session"
    assert checks == [
        "reconcile",
        ("not_erased", "owner-person"),
        ("recover", "owner-person", "browser-hint", "voice-request-id"),
        ("not_erased", "owner-person"),
    ]


@pytest.mark.asyncio
async def test_active_discovery_recovery_sanitizes_reconciliation_failure(monkeypatch):
    async def authorize(_request, _person_id):
        return None

    async def fail_reconciliation():
        raise RuntimeError("private database diagnostics")

    monkeypatch.setattr(career_main, "authorize_person", authorize)
    monkeypatch.setattr(
        career_main,
        "_ensure_legacy_erasure_reconciliation",
        fail_reconciliation,
    )

    with pytest.raises(HTTPException) as error:
        await career_main.active_discovery_session(
            "owner-person",
            session_id_hint=None,
        )

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "discovery_recovery_unavailable",
        "message": "Career discovery state is temporarily unavailable. Please retry.",
        "retryable": True,
    }
    assert "private database diagnostics" not in str(error.value.detail)


@pytest.mark.asyncio
async def test_phase1_route_surfaces_durable_erasure_as_gone(monkeypatch):
    async def authorize(_request, _person_id):
        return None

    async def active():
        return None

    async def erased(**_kwargs):
        raise career_main.semantic_memory.PersonErasedError("durably erased")

    async def persist(**_kwargs):
        return "phase1-event-id"

    monkeypatch.setattr(career_main, "authorize_person", authorize)
    monkeypatch.setattr(career_main, "_ensure_legacy_erasure_reconciliation", active)
    monkeypatch.setattr(career_main.episodic_memory, "write_event", persist)
    monkeypatch.setattr(career_main, "ingest_phase1", erased)

    with pytest.raises(HTTPException) as error:
        await career_main.ingest_phase1_endpoint(
            career_main.Phase1Request(
                person_id="erased-person",
                salary_target=25,
            )
        )

    assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_phase1_route_rejects_unreconciled_legacy_tombstone_before_write(monkeypatch):
    ingest_called = False

    async def authorize(_request, _person_id):
        return None

    async def graph_tombstone():
        raise HTTPException(status_code=410, detail="identity is graph-tombstoned")

    async def ingest(**_kwargs):
        nonlocal ingest_called
        ingest_called = True
        return {"status": "ok"}

    monkeypatch.setattr(career_main, "authorize_person", authorize)
    monkeypatch.setattr(
        career_main,
        "_ensure_legacy_erasure_reconciliation",
        graph_tombstone,
    )
    monkeypatch.setattr(career_main, "ingest_phase1", ingest)

    with pytest.raises(HTTPException) as error:
        await career_main.ingest_phase1_endpoint(
            career_main.Phase1Request(
                person_id="graph-erased-person",
                salary_target=25,
            )
        )

    assert error.value.status_code == 410
    assert ingest_called is False


@pytest.mark.asyncio
async def test_legacy_profile_write_obeys_durable_erasure_guard(monkeypatch):
    connect_called = False

    @asynccontextmanager
    async def reject_erased_person(person_id):
        assert person_id == "erased-person"
        raise coaching_memory.semantic_memory.PersonErasedError("durably erased")
        yield  # pragma: no cover - required for an async context manager

    async def connect():
        nonlocal connect_called
        connect_called = True
        raise AssertionError("profile storage must not open after erasure")

    monkeypatch.setattr(
        coaching_memory.semantic_memory,
        "person_ingestion_guard",
        reject_erased_person,
    )
    monkeypatch.setattr(coaching_memory, "connect", connect)

    with pytest.raises(coaching_memory.semantic_memory.PersonErasedError):
        await coaching_memory.set_profile("erased-person", "private summary")

    assert connect_called is False


@pytest.mark.asyncio
async def test_profile_route_reports_storage_failure_as_retryable(monkeypatch):
    async def authorize(_request, _person_id):
        return None

    async def unavailable(_person_id, _summary):
        return False

    monkeypatch.setattr(brain_main, "_require_network_person_owner", authorize)
    monkeypatch.setattr(coaching_memory, "set_profile", unavailable)

    with pytest.raises(HTTPException) as error:
        await brain_main.brain_set_profile(
            brain_main.ProfileRequest(
                user_id="owner-person",
                summary="private summary",
            )
        )

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "profile_storage_unavailable",
        "message": "Your coaching profile could not be saved. Please retry.",
        "retryable": True,
    }


@pytest.mark.asyncio
async def test_profile_route_maps_erasure_guard_outage_to_retryable(monkeypatch):
    connect_called = False

    async def authorize(_request, _person_id):
        return None

    @asynccontextmanager
    async def unavailable_guard(person_id):
        assert person_id == "owner-person"
        raise RuntimeError("privacy database unavailable")
        yield  # pragma: no cover - required for an async context manager

    async def connect():
        nonlocal connect_called
        connect_called = True
        raise AssertionError("profile connection must not bypass the guard")

    monkeypatch.setattr(brain_main, "_require_network_person_owner", authorize)
    monkeypatch.setattr(
        coaching_memory.semantic_memory,
        "person_ingestion_guard",
        unavailable_guard,
    )
    monkeypatch.setattr(coaching_memory, "connect", connect)

    with pytest.raises(HTTPException) as error:
        await brain_main.brain_set_profile(
            brain_main.ProfileRequest(
                user_id="owner-person",
                summary="private summary",
            )
        )

    assert connect_called is False
    assert error.value.status_code == 503
    assert error.value.detail["error"] == "profile_storage_unavailable"
    assert error.value.detail["retryable"] is True


@pytest.mark.asyncio
async def test_discovery_completion_maps_invalid_extraction_to_retryable_502(
    monkeypatch,
):
    async def status(_session_id):
        return {"person_id": "owner-person"}

    async def allow(*_args, **_kwargs):
        return None

    async def incomplete(_session_id):
        return {
            "status": "error",
            "reason": "extraction_validation_failed",
            "detail": "goals.target_role must be a string",
            "raw": "private provider output",
            "tokens_used": 42,
            "estimated_cost_usd": 0.001,
            "ai_usage": {"total": {"total_tokens": 42}},
        }

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setattr(career_main, "authorize_person", allow)
    monkeypatch.setattr(career_main, "_require_graph_person_active", allow)
    monkeypatch.setattr(career_main, "_require_active_person", allow)
    monkeypatch.setattr(career_main, "complete_discovery", incomplete)

    with pytest.raises(HTTPException) as error:
        await career_main.discovery_complete("session-1")

    assert error.value.status_code == 502
    assert error.value.detail == {
        "error": "discovery_extraction_failed",
        "reason": "extraction_validation_failed",
        "session_id": "session-1",
        "retryable": True,
        "detail": "goals.target_role must be a string",
        "tokens_used": 42,
        "estimated_cost_usd": 0.001,
        "ai_usage": {"total": {"total_tokens": 42}},
    }
    assert "raw" not in error.value.detail


@pytest.mark.asyncio
async def test_discovery_completion_keeps_completed_result(monkeypatch):
    async def status(_session_id):
        return {"person_id": "owner-person"}

    async def allow(*_args, **_kwargs):
        return None

    completed = {
        "status": "completed",
        "session_id": "session-2",
        "person_id": "owner-person",
    }

    async def complete(_session_id):
        return completed

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setattr(career_main, "authorize_person", allow)
    monkeypatch.setattr(career_main, "_require_graph_person_active", allow)
    monkeypatch.setattr(career_main, "_require_active_person", allow)
    monkeypatch.setattr(career_main, "complete_discovery", complete)

    assert await career_main.discovery_complete("session-2") == completed


@pytest.mark.asyncio
async def test_discovery_completion_sanitizes_unexpected_provider_failure(monkeypatch):
    async def status(_session_id):
        return {"person_id": "owner-person"}

    async def allow(*_args, **_kwargs):
        return None

    async def fail(_session_id):
        raise RuntimeError("provider body containing private transcript")

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setattr(career_main, "authorize_person", allow)
    monkeypatch.setattr(career_main, "_require_graph_person_active", allow)
    monkeypatch.setattr(career_main, "complete_discovery", fail)

    with pytest.raises(HTTPException) as error:
        await career_main.discovery_complete("session-3")

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "discovery_completion_unavailable",
        "message": "Career discovery could not be completed. Please retry.",
        "retryable": True,
    }
    assert "private transcript" not in str(error.value.detail)


@pytest.mark.asyncio
async def test_discovery_message_sanitizes_unexpected_provider_failure(monkeypatch):
    called = False

    async def status(_session_id):
        return {"person_id": "owner-person"}

    async def allow(*_args, **_kwargs):
        return None

    async def fail(_session_id, _message, *, request_id=None):
        nonlocal called
        called = True
        assert request_id == "discovery-private-2"
        raise RuntimeError("provider body containing private answer")

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setattr(career_main, "authorize_person", allow)
    monkeypatch.setattr(career_main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(career_main, "_require_active_person", allow)
    monkeypatch.setattr(career_main, "send_message", fail)

    with pytest.raises(HTTPException) as error:
        await career_main.discovery_message(
            "session-4",
            career_main.DiscoveryMessageRequest(
                message="A private answer",
                request_id="discovery-private-2",
            ),
        )

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "discovery_message_unavailable",
        "message": "Your answer could not be processed. Please retry.",
        "interaction_stored": False,
        "retryable": True,
    }
    assert called is True
    assert "private answer" not in str(error.value.detail)


@pytest.mark.asyncio
async def test_discovery_message_reports_when_answer_survived_provider_failure(
    monkeypatch,
):
    async def status(_session_id):
        return {"person_id": "owner-person"}

    async def allow(*_args, **_kwargs):
        return None

    async def fail(*_args, **_kwargs):
        raise career_main.DiscoveryAnswerStoredError("private provider body")

    monkeypatch.setattr(career_main, "get_session_status", status)
    monkeypatch.setattr(career_main, "authorize_person", allow)
    monkeypatch.setattr(career_main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(career_main, "_require_active_person", allow)
    monkeypatch.setattr(career_main, "send_message", fail)

    with pytest.raises(HTTPException) as error:
        await career_main.discovery_message(
            "session-4",
            career_main.DiscoveryMessageRequest(
                message="A durable private answer",
                request_id="discovery-request-1",
            ),
        )

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "discovery_processing_unavailable",
        "message": (
            "Your answer was saved, but Career Discovery could not continue. "
            "Please retry."
        ),
        "interaction_stored": True,
        "retryable": True,
    }
    assert "private provider body" not in str(error.value.detail)
