from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from authn import AuthenticatedUser, SessionConfig, create_session_token
from brain_api import auth as brain_auth
from career_dna_service import main as career_main
from career_dna_service.privacy import auth as career_auth


SESSION_SECRET = "authorization-test-secret-" + ("x" * 48)


def _config() -> SessionConfig:
    return SessionConfig(
        secret=SESSION_SECRET,
        cookie_name="authorization_test_session",
        ttl_seconds=3600,
        required=True,
    )


def _request(*, cookie: str = "", headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (name.lower().encode(), value.encode())
        for name, value in (headers or {}).items()
    ]
    if cookie:
        raw_headers.append((b"cookie", cookie.encode()))
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/protected",
            "raw_path": b"/protected",
            "query_string": b"",
            "headers": raw_headers,
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
        }
    )


def _session_cookie(person_id: str = "mapped-person-id") -> tuple[SessionConfig, str]:
    config = _config()
    token, _ = create_session_token(
        AuthenticatedUser(
            subject="google-provider-subject",
            person_id=person_id,
            email="candidate@example.com",
            name="Candidate",
        ),
        config,
    )
    return config, f"{config.cookie_name}={token}"


@pytest.mark.asyncio
async def test_brain_google_session_uses_mapped_person_and_never_grants_recruiter(
    monkeypatch,
):
    config, cookie = _session_cookie()
    monkeypatch.setattr(brain_auth, "SESSION_CONFIG", config)
    request = _request(cookie=cookie)

    principal = await brain_auth.current_principal(request)

    assert principal is not None
    assert principal.subject == "mapped-person-id"
    assert principal.roles == frozenset({"candidate"})
    with pytest.raises(HTTPException) as error:
        await brain_auth.require_recruiter(request)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_career_dna_google_session_enforces_owner_scope(monkeypatch):
    config, cookie = _session_cookie()
    monkeypatch.setattr(career_auth, "_session_config", config)
    monkeypatch.setattr(
        career_auth,
        "ensure_person_not_erased",
        lambda _person_id: _async_value(None),
    )
    request = _request(cookie=cookie)

    principal = await career_auth.authorize_person(request, "mapped-person-id")

    assert principal.subject == "mapped-person-id"
    assert principal.roles == frozenset({"candidate"})
    with pytest.raises(HTTPException) as error:
        await career_auth.authorize_person(request, "another-person-id")
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_career_session_epoch_rejects_a_pre_deletion_cookie(monkeypatch):
    user = AuthenticatedUser(
        subject="google-provider-subject",
        person_id="mapped-person-id",
        email="candidate@example.com",
        name="Candidate",
        identity_epoch=3,
    )
    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_identity_epoch",
        lambda _person_id: _async_value(4),
    )

    assert await career_main._session_identity_is_current(user) is False


@pytest.mark.asyncio
async def test_brain_rejects_insecure_google_session_in_mixed_production_auth(
    monkeypatch,
):
    config, cookie = _session_cookie()
    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setattr(brain_auth, "SESSION_CONFIG", config)
    monkeypatch.setattr(brain_auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(
        brain_auth,
        "app_settings",
        SimpleNamespace(
            google_client_id="test-client.apps.googleusercontent.com",
        ),
    )

    with pytest.raises(HTTPException) as error:
        await brain_auth.current_principal(_request(cookie=cookie))

    assert error.value.status_code == 401
    assert error.value.detail == "missing bearer token"


@pytest.mark.asyncio
async def test_career_dna_rejects_insecure_google_session_in_mixed_production_auth(
    monkeypatch,
):
    config, cookie = _session_cookie()
    monkeypatch.setenv("CAREER_DNA_ENV", "production")
    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "hybrid")
    monkeypatch.setenv("AUTH_ISSUER", "https://identity.example.test")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://identity.example.test/jwks")
    monkeypatch.setenv("AUTH_AUDIENCE", "career-dna")
    monkeypatch.setattr(career_auth, "_session_config", config)
    monkeypatch.setattr(
        career_auth,
        "app_settings",
        SimpleNamespace(
            google_client_id="test-client.apps.googleusercontent.com",
        ),
    )

    with pytest.raises(HTTPException) as error:
        await career_auth.authorize_person(
            _request(cookie=cookie),
            "mapped-person-id",
        )

    assert error.value.status_code == 401
    assert error.value.detail == "missing bearer token"


@pytest.mark.asyncio
async def test_verified_legacy_service_state_is_honored_by_both_authorizers():
    brain_request = _request()
    brain_request.state.auth_internal_service = True
    career_request = _request()
    career_request.state.auth_internal_service = True

    brain_principal = await brain_auth.require_authenticated(
        brain_request,
        allow_internal=True,
    )
    career_principal = await career_auth.require_internal(career_request)

    assert brain_principal.internal is True
    assert career_principal.internal is True


async def _async_value(value):
    return value
