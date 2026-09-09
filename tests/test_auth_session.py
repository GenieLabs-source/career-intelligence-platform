from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from authn import (
    AuthenticatedUser,
    SessionAuthMiddleware,
    SessionConfig,
    SessionError,
    create_session_token,
    decode_session_token,
    internal_service_headers,
    require_person_access,
)


SECRET = "session-test-secret-" + ("x" * 48)


def _config(*, required: bool = True, secret: str = SECRET) -> SessionConfig:
    return SessionConfig(
        secret=secret,
        cookie_name="test_session",
        ttl_seconds=3600,
        required=required,
    )


def _user(person_id: str = "person-1") -> AuthenticatedUser:
    return AuthenticatedUser(
        subject="google-subject-1",
        person_id=person_id,
        email="person@example.com",
        name="Test Person",
    )


def test_signed_session_round_trip_and_expiry():
    config = _config()
    token, issued = create_session_token(_user(), config, now=1_000)

    decoded = decode_session_token(token, config, now=1_001)

    assert decoded.person_id == "person-1"
    assert decoded.subject == "google-subject-1"
    assert decoded.csrf_token == issued.csrf_token
    assert decoded.expires_at == 4_600

    try:
        decode_session_token(token, config, now=4_600)
    except SessionError as exc:
        assert "expired" in str(exc).lower()
    else:
        raise AssertionError("expired sessions must be rejected")


def test_signed_session_rejects_tampering_and_wrong_secret():
    config = _config()
    token, _ = create_session_token(_user(), config, now=1_000)
    payload, signature = token.split(".", 1)
    replacement = "A" if payload[-1] != "A" else "B"
    tampered = f"{payload[:-1]}{replacement}.{signature}"

    for candidate, candidate_config in (
        (tampered, config),
        (token, _config(secret="different-secret-" + ("z" * 48))),
    ):
        try:
            decode_session_token(candidate, candidate_config, now=1_001)
        except SessionError:
            continue
        raise AssertionError("tampered or cross-secret sessions must be rejected")


def _protected_app(
    config: SessionConfig,
    *,
    session_validator=None,
    deletion_retry_validator=None,
) -> FastAPI:
    app = FastAPI()
    app.add_middleware(
        SessionAuthMiddleware,
        config=config,
        public_paths={"/public"},
        session_validator=session_validator,
        deletion_retry_validator=deletion_retry_validator,
    )

    @app.get("/public")
    async def public():
        return {"status": "public"}

    @app.get("/person/{person_id}")
    async def read_person(person_id: str, request: Request):
        return {
            "person_id": require_person_access(request, person_id, config),
        }

    @app.post("/person/{person_id}")
    async def write_person(person_id: str, request: Request):
        return {
            "person_id": require_person_access(request, person_id, config),
        }

    @app.delete("/user/{person_id}")
    async def delete_person(person_id: str, request: Request):
        return {
            "person_id": require_person_access(request, person_id, config),
        }

    return app


def _without_identity_epoch(token: str, config: SessionConfig) -> str:
    encoded_payload, _signature = token.split(".", 1)
    padded = encoded_payload + ("=" * (-len(encoded_payload) % 4))
    payload = json.loads(base64.urlsafe_b64decode(padded))
    payload.pop("identity_epoch", None)
    encoded_payload = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    ).rstrip(b"=").decode()
    signature = hmac.new(
        config.secret.encode(),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    return f"{encoded_payload}.{encoded_signature}"


def test_session_identity_epoch_round_trip_and_legacy_default():
    config = _config()
    token, _issued = create_session_token(
        AuthenticatedUser(
            subject="google-subject-1",
            person_id="person-1",
            email="person@example.com",
            name="Test Person",
            identity_epoch=7,
        ),
        config,
    )
    assert decode_session_token(token, config).identity_epoch == 7

    legacy_token = _without_identity_epoch(token, config)
    assert decode_session_token(legacy_token, config).identity_epoch == 0


def test_session_identity_validator_rejects_pre_deletion_cookie():
    config = _config()
    current_epoch = 0

    async def identity_current(user):
        return user.identity_epoch == current_epoch

    token, _issued = create_session_token(_user(), config)
    client = TestClient(
        _protected_app(config, session_validator=identity_current)
    )
    client.cookies.set(config.cookie_name, token)
    assert client.get("/person/person-1").status_code == 200

    current_epoch = 1
    response = client.get("/person/person-1")

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication session is no longer valid."
    assert "Max-Age=0" in response.headers["set-cookie"]


def test_session_identity_validator_fails_closed_when_status_is_unavailable():
    config = _config()

    async def unavailable(_user):
        raise RuntimeError("database unavailable")

    token, _issued = create_session_token(_user(), config)
    client = TestClient(_protected_app(config, session_validator=unavailable))
    client.cookies.set(config.cookie_name, token)

    response = client.get("/person/person-1")

    assert response.status_code == 503
    assert config.cookie_name in client.cookies


def test_old_epoch_cookie_can_only_retry_its_own_in_progress_deletion():
    config = _config()
    deletion_in_progress = True

    async def identity_current(_user):
        return False

    async def deletion_retry(request, user):
        return (
            deletion_in_progress
            and request.method == "DELETE"
            and request.url.path == f"/user/{user.person_id}"
        )

    token, issued = create_session_token(_user(), config)
    client = TestClient(_protected_app(
        config,
        session_validator=identity_current,
        deletion_retry_validator=deletion_retry,
    ))
    client.cookies.set(config.cookie_name, token)

    retry = client.delete(
        "/user/person-1",
        headers={"X-CSRF-Token": issued.csrf_token},
    )
    assert retry.status_code == 200
    assert retry.json() == {"person_id": "person-1"}

    for method, path in (
        ("GET", "/person/person-1"),
        ("DELETE", "/user/person-2"),
    ):
        client.cookies.set(config.cookie_name, token)
        response = client.request(
            method,
            path,
            headers={"X-CSRF-Token": issued.csrf_token},
        )
        assert response.status_code == 401

    deletion_in_progress = False
    client.cookies.set(config.cookie_name, token)
    after_reactivation = client.delete(
        "/user/person-1",
        headers={"X-CSRF-Token": issued.csrf_token},
    )
    assert after_reactivation.status_code == 401


def test_required_auth_enforces_session_csrf_and_person_scope():
    config = _config()
    token, issued = create_session_token(_user(), config)
    client = TestClient(_protected_app(config))

    assert client.get("/public").status_code == 200
    assert client.get("/person/person-1").status_code == 401

    client.cookies.set(config.cookie_name, token)
    assert client.get("/person/person-1").status_code == 200
    assert client.get("/person/person-2").status_code == 403
    assert client.post("/person/person-1").status_code == 403
    assert client.post(
        "/person/person-1",
        headers={"X-CSRF-Token": issued.csrf_token},
    ).status_code == 200


def test_internal_service_credential_is_required_and_bypasses_user_csrf():
    config = _config()
    client = TestClient(_protected_app(config))

    assert client.get(
        "/person/internal-person",
        headers={"X-Job-Genie-Service-Token": "wrong"},
    ).status_code == 401

    headers = internal_service_headers(config)
    response = client.post("/person/internal-person", headers=headers)

    assert response.status_code == 200
    assert response.json()["person_id"] == "internal-person"
    assert headers["X-Job-Genie-Service-Token"] != config.secret


def test_auth_disabled_preserves_local_and_test_compatibility():
    config = _config(required=False, secret="")
    client = TestClient(_protected_app(config))

    response = client.post("/person/demo-person")

    assert response.status_code == 200
    assert response.json()["person_id"] == "demo-person"


def test_required_person_scope_fails_closed_without_request_context():
    with pytest.raises(HTTPException) as error:
        require_person_access(None, "person-1", _config())

    assert error.value.status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer oidc-token"},
        {"X-Brain-Internal-Secret": "release-service-secret"},
    ],
)
def test_oidc_and_release_service_credentials_do_not_require_google_session_config(
    headers,
    monkeypatch,
):
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "release-service-secret")
    config = _config(required=True, secret="")
    app = FastAPI()
    app.add_middleware(SessionAuthMiddleware, config=config)

    @app.get("/protected")
    async def protected():
        return {"reached": True}

    client = TestClient(app)
    client.cookies.set(config.cookie_name, "stale.invalid")

    response = client.get("/protected", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"reached": True}


def test_invalid_release_service_header_does_not_bypass_session_or_csrf(monkeypatch):
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "expected-service-secret")
    config = _config(required=True, secret="")
    app = FastAPI()
    app.add_middleware(SessionAuthMiddleware, config=config)

    @app.post("/protected")
    async def protected():
        return {"reached": True}

    response = TestClient(app).post(
        "/protected",
        headers={"X-Brain-Internal-Secret": "wrong-service-secret"},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "authentication_not_configured"


def test_disallowed_session_is_rejected_before_middleware_only_route():
    config = _config()
    token, _ = create_session_token(_user(), config)
    app = FastAPI()
    app.add_middleware(
        SessionAuthMiddleware,
        config=config,
        session_allowed=lambda: False,
    )

    @app.get("/protected")
    async def protected(request: Request):
        return {
            "person_id": getattr(request.state, "auth_user", None).person_id,
        }

    client = TestClient(app)
    client.cookies.set(config.cookie_name, token)

    response = client.get("/protected")

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication session is not available."
    assert config.cookie_name not in response.cookies


def test_disallowed_session_does_not_block_alternative_bearer_credential():
    config = _config()
    app = FastAPI()
    app.add_middleware(
        SessionAuthMiddleware,
        config=config,
        session_allowed=lambda: False,
    )

    @app.get("/protected")
    async def protected():
        return {"reached": True}

    response = TestClient(app).get(
        "/protected",
        headers={"Authorization": "Bearer oidc-token"},
    )

    assert response.status_code == 200
    assert response.json() == {"reached": True}
