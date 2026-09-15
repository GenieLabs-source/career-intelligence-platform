from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any

from starlette.responses import Response


_SESSION_ISSUER = "job-genie"
_SESSION_VERSION = 1
# Cookies minted before email/password sign-in existed carry "google" and keep
# verifying; only these two providers ever issue a browser session.
_SESSION_PROVIDERS = frozenset({"google", "password"})
_MIN_SECRET_BYTES = 32
_INTERNAL_SERVICE_CONTEXT = b"job-genie:internal-service:v1"


class SessionError(ValueError):
    pass


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    try:
        padded = value + ("=" * (-len(value) % 4))
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    except (ValueError, TypeError) as exc:
        raise SessionError("Session token is malformed") from exc


def _nonempty_string(
    payload: dict[str, Any],
    name: str,
    *,
    max_length: int,
) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise SessionError(f"Session {name} is invalid")
    value = value.strip()
    if len(value) > max_length:
        raise SessionError(f"Session {name} is too long")
    return value


@dataclass(frozen=True)
class SessionConfig:
    secret: str
    cookie_name: str = "job_genie_session"
    ttl_seconds: int = 28_800
    secure_cookie: bool = False
    required: bool = False

    @classmethod
    def from_settings(cls, settings: Any) -> "SessionConfig":
        return cls(
            secret=settings.auth_session_secret,
            cookie_name=settings.auth_cookie_name,
            ttl_seconds=settings.auth_session_ttl_seconds,
            secure_cookie=settings.auth_cookie_secure,
            required=settings.auth_required,
        )

    @property
    def configured(self) -> bool:
        secret = self.secret.encode("utf-8")
        return (
            len(secret) >= _MIN_SECRET_BYTES
            and self.cookie_name.strip() != ""
            and 300 <= self.ttl_seconds <= 604_800
        )


@dataclass(frozen=True)
class AuthenticatedUser:
    subject: str
    person_id: str
    email: str
    name: str
    picture: str = ""
    hosted_domain: str = ""
    csrf_token: str = ""
    issued_at: int = 0
    expires_at: int = 0
    # Durable account-lifetime generation. Legacy v1 cookies omit the claim and
    # decode as epoch 0, so active pre-rollout sessions remain valid while a
    # delete/reactivate transition (epoch > 0) invalidates every older cookie.
    identity_epoch: int = 0
    # Which sign-in minted this session: "google" or "password". Read back for
    # audit and so a password-only policy can be enforced per provider later.
    provider: str = "google"

    def with_session(
        self,
        *,
        issued_at: int,
        expires_at: int,
        csrf_token: str,
    ) -> "AuthenticatedUser":
        return replace(
            self,
            issued_at=issued_at,
            expires_at=expires_at,
            csrf_token=csrf_token,
        )

    def public_dict(self) -> dict[str, str]:
        return {
            "person_id": self.person_id,
            "email": self.email,
            "name": self.name,
            "picture": self.picture,
        }


def create_session_token(
    user: AuthenticatedUser,
    config: SessionConfig,
    *,
    now: int | None = None,
) -> tuple[str, AuthenticatedUser]:
    if not config.configured:
        raise SessionError(
            "AUTH_SESSION_SECRET must contain at least 32 bytes"
        )
    if type(user.identity_epoch) is not int or user.identity_epoch < 0:
        raise SessionError("Session identity epoch is invalid")
    if user.provider not in _SESSION_PROVIDERS:
        raise SessionError("Session provider is invalid")
    issued_at = int(time.time() if now is None else now)
    session_user = user.with_session(
        issued_at=issued_at,
        expires_at=issued_at + config.ttl_seconds,
        csrf_token=secrets.token_urlsafe(32),
    )
    payload = {
        "v": _SESSION_VERSION,
        "iss": _SESSION_ISSUER,
        "provider": session_user.provider,
        "sub": session_user.subject,
        "person_id": session_user.person_id,
        "email": session_user.email,
        "name": session_user.name,
        "picture": session_user.picture,
        "hd": session_user.hosted_domain,
        "csrf": session_user.csrf_token,
        "iat": session_user.issued_at,
        "exp": session_user.expires_at,
        "identity_epoch": session_user.identity_epoch,
    }
    encoded_payload = _b64encode(
        json.dumps(
            payload,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    signature = hmac.new(
        config.secret.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_b64encode(signature)}", session_user


def decode_session_token(
    token: str,
    config: SessionConfig,
    *,
    now: int | None = None,
) -> AuthenticatedUser:
    if not config.configured:
        raise SessionError("Authentication session signing is not configured")
    if not isinstance(token, str) or token.count(".") != 1:
        raise SessionError("Session token is malformed")
    encoded_payload, encoded_signature = token.split(".", 1)
    expected_signature = hmac.new(
        config.secret.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    supplied_signature = _b64decode(encoded_signature)
    if not hmac.compare_digest(expected_signature, supplied_signature):
        raise SessionError("Session signature is invalid")
    try:
        payload = json.loads(_b64decode(encoded_payload))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SessionError("Session payload is malformed") from exc
    if not isinstance(payload, dict):
        raise SessionError("Session payload is malformed")
    if payload.get("v") != _SESSION_VERSION or payload.get("iss") != _SESSION_ISSUER:
        raise SessionError("Session issuer or version is invalid")
    provider = payload.get("provider")
    if provider not in _SESSION_PROVIDERS:
        raise SessionError("Session provider is invalid")

    issued_at = payload.get("iat")
    expires_at = payload.get("exp")
    if isinstance(issued_at, bool) or not isinstance(issued_at, int):
        raise SessionError("Session issue time is invalid")
    if isinstance(expires_at, bool) or not isinstance(expires_at, int):
        raise SessionError("Session expiry is invalid")
    current_time = int(time.time() if now is None else now)
    if issued_at > current_time + 60:
        raise SessionError("Session issue time is in the future")
    if expires_at <= current_time:
        raise SessionError("Session has expired")
    if expires_at - issued_at > 604_800:
        raise SessionError("Session lifetime is invalid")

    identity_epoch = payload.get("identity_epoch", 0)
    if type(identity_epoch) is not int or identity_epoch < 0:
        raise SessionError("Session identity epoch is invalid")

    csrf_token = _nonempty_string(payload, "csrf", max_length=200)
    if len(csrf_token) < 32:
        raise SessionError("Session CSRF token is invalid")
    email = _nonempty_string(payload, "email", max_length=320).lower()
    if "@" not in email:
        raise SessionError("Session email is invalid")
    return AuthenticatedUser(
        subject=_nonempty_string(payload, "sub", max_length=255),
        person_id=_nonempty_string(payload, "person_id", max_length=200),
        email=email,
        name=_nonempty_string(payload, "name", max_length=200),
        picture=str(payload.get("picture") or "")[:2048],
        hosted_domain=str(payload.get("hd") or "")[:255].lower(),
        csrf_token=csrf_token,
        issued_at=issued_at,
        expires_at=expires_at,
        identity_epoch=identity_epoch,
        provider=provider,
    )


def set_session_cookie(
    response: Response,
    token: str,
    config: SessionConfig,
) -> None:
    response.set_cookie(
        key=config.cookie_name,
        value=token,
        max_age=config.ttl_seconds,
        httponly=True,
        secure=config.secure_cookie,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, config: SessionConfig) -> None:
    response.delete_cookie(
        key=config.cookie_name,
        httponly=True,
        secure=config.secure_cookie,
        samesite="lax",
        path="/",
    )


def internal_service_token(config: SessionConfig) -> str:
    if not config.configured:
        return ""
    return hmac.new(
        config.secret.encode("utf-8"),
        _INTERNAL_SERVICE_CONTEXT,
        hashlib.sha256,
    ).hexdigest()


def internal_service_headers(config: SessionConfig) -> dict[str, str]:
    token = internal_service_token(config)
    return {"X-Job-Genie-Service-Token": token} if token else {}
