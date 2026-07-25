from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from authn import SessionConfig
from brain_api import auth


CLIENT_ID = "test-client.apps.googleusercontent.com"
SESSION_SECRET = "google-auth-test-secret-" + ("s" * 48)


def _settings(*, allowed_domains: tuple[str, ...] = ()):
    return SimpleNamespace(
        google_client_id=CLIENT_ID,
        auth_allowed_google_domains=allowed_domains,
        auth_required=True,
        auth_allow_demo_login=False,
    )


def _claims(**overrides):
    return {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-subject-123",
        "email": "person@example.com",
        "email_verified": True,
        "name": "Test Person",
        "picture": "https://example.com/person.png",
        "hd": "example.com",
        **overrides,
    }


@pytest.mark.asyncio
async def test_google_claim_validation_requires_verified_expected_identity(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings())
    monkeypatch.setattr(auth, "_verify_google_token_sync", lambda _token: _claims())

    validated = await auth.verify_google_credential("credential")

    assert validated["sub"] == "google-subject-123"

    monkeypatch.setattr(
        auth,
        "_verify_google_token_sync",
        lambda _token: _claims(aud="another-client.apps.googleusercontent.com"),
    )
    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")
    assert error.value.status_code == 401

    monkeypatch.setattr(
        auth,
        "_verify_google_token_sync",
        lambda _token: _claims(email_verified=False),
    )
    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_google_workspace_allowlist_uses_hosted_domain_claim(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings(allowed_domains=("allowed.com",)))
    monkeypatch.setattr(
        auth,
        "_verify_google_token_sync",
        lambda _token: _claims(email="person@allowed.com", hd=""),
    )

    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")

    assert error.value.status_code == 403
    assert "domain" in str(error.value.detail).lower()


@pytest.mark.asyncio
async def test_google_verification_outage_fails_closed(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings())

    def unavailable(_token):
        raise RuntimeError("certificate endpoint unavailable")

    monkeypatch.setattr(auth, "_verify_google_token_sync", unavailable)

    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")

    assert error.value.status_code == 503
    assert "temporarily unavailable" in str(error.value.detail).lower()


def test_google_subject_maps_to_a_stable_non_email_person_id():
    first = auth._proposed_person_id("google-subject-123")
    second = auth._proposed_person_id("google-subject-123")

    assert first == second
    assert first != auth._proposed_person_id("google-subject-456")
    assert "person@example.com" not in first


@pytest.mark.asyncio
async def test_auth_schema_initializes_idempotent_table_and_index(monkeypatch):
    executed: list[str] = []

    class Connection:
        async def execute(self, statement):
            executed.append(statement)

        async def close(self):
            executed.append("closed")

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")

    await auth.initialize_auth_schema()

    assert "CREATE TABLE IF NOT EXISTS auth_accounts" in executed[0]
    assert "CREATE INDEX IF NOT EXISTS auth_accounts_email_idx" in executed[1]
    assert executed[-1] == "closed"


@pytest.mark.asyncio
async def test_google_login_session_restore_and_logout_integration(monkeypatch):
    config = SessionConfig(
        secret=SESSION_SECRET,
        cookie_name="auth_test_session",
        ttl_seconds=3600,
        required=True,
    )
    monkeypatch.setattr(auth, "session_config", config)
    monkeypatch.setattr(auth, "app_settings", _settings())
    monkeypatch.setattr(auth, "google_auth_configured", lambda: True)
    monkeypatch.setattr(
        auth,
        "verify_google_credential",
        lambda _credential: _async_value(_claims()),
    )
    monkeypatch.setattr(
        auth,
        "upsert_auth_account",
        lambda _claims: _async_value("server-person-id"),
    )

    app = FastAPI()
    app.include_router(auth.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        config_response = await client.get("/auth/config")
        assert config_response.status_code == 200
        login_csrf = config_response.json()["csrf_token"]

        login_response = await client.post(
            "/auth/google",
            json={
                "credential": "credential-" + ("x" * 120),
                "csrf_token": login_csrf,
            },
        )
        assert login_response.status_code == 200
        login = login_response.json()
        assert login["user"]["person_id"] == "server-person-id"
        assert "HttpOnly" in login_response.headers["set-cookie"]
        assert "SameSite=lax" in login_response.headers["set-cookie"]

        restored = await client.get("/auth/me")
        assert restored.status_code == 200
        assert restored.json()["authenticated"] is True
        assert restored.json()["user"]["person_id"] == "server-person-id"

        missing_csrf = await client.post("/auth/logout")
        assert missing_csrf.status_code == 403
        logout = await client.post(
            "/auth/logout",
            headers={"X-CSRF-Token": login["csrf_token"]},
        )
        assert logout.status_code == 200
        assert (await client.get("/auth/me")).json() == {"authenticated": False}


async def _async_value(value):
    return value
