from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import uuid
from typing import Any

import asyncpg
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from authn import (
    AuthenticatedUser,
    SessionConfig,
    SessionError,
    clear_session_cookie,
    create_session_token,
    get_authenticated_user,
    set_session_cookie,
)
from settings import settings as app_settings


router = APIRouter(prefix="/auth", tags=["Authentication"])
session_config = SessionConfig.from_settings(app_settings)

_LOGIN_CSRF_COOKIE = "job_genie_login_csrf"
_LOGIN_CSRF_TTL_SECONDS = 600
_GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
_ACCOUNT_NAMESPACE = uuid.UUID("8335bb1e-8e8d-4c70-a155-3ffc89289b1d")

_CREATE_AUTH_ACCOUNTS_SQL = """
    CREATE TABLE IF NOT EXISTS auth_accounts (
        provider TEXT NOT NULL,
        provider_subject TEXT NOT NULL,
        person_id TEXT NOT NULL UNIQUE,
        email TEXT NOT NULL,
        display_name TEXT NOT NULL,
        picture_url TEXT,
        hosted_domain TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_login_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (provider, provider_subject)
    )
"""

_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS auth_accounts_email_idx ON auth_accounts (email)
"""

_UPSERT_AUTH_ACCOUNT_SQL = """
    INSERT INTO auth_accounts (
        provider,
        provider_subject,
        person_id,
        email,
        display_name,
        picture_url,
        hosted_domain
    )
    VALUES ('google', $1, $2, $3, $4, $5, $6)
    ON CONFLICT (provider, provider_subject) DO UPDATE
    SET email = EXCLUDED.email,
        display_name = EXCLUDED.display_name,
        picture_url = EXCLUDED.picture_url,
        hosted_domain = EXCLUDED.hosted_domain,
        updated_at = now(),
        last_login_at = now()
    RETURNING person_id
"""


class GoogleCredentialRequest(BaseModel):
    credential: str = Field(min_length=100, max_length=20_000)
    csrf_token: str = Field(min_length=32, max_length=200)


def _asyncpg_dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    return (
        f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'postgres')}:"
        f"{os.environ.get('POSTGRES_PORT', '5432')}/{os.environ['POSTGRES_DB']}"
    )


def google_auth_configured() -> bool:
    client_id = app_settings.google_client_id
    return (
        session_config.configured
        and bool(client_id)
        and "YOUR_CLIENT_ID" not in client_id
        and client_id.endswith(".apps.googleusercontent.com")
    )


def _verify_google_token_sync(credential: str) -> dict[str, Any]:
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(
        credential,
        google_requests.Request(),
        app_settings.google_client_id,
        clock_skew_in_seconds=10,
    )


async def verify_google_credential(credential: str) -> dict[str, Any]:
    try:
        claims = await asyncio.to_thread(_verify_google_token_sync, credential)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=401,
            detail="Google credential is invalid or expired.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Google identity verification is temporarily unavailable.",
        ) from exc
    if not isinstance(claims, dict):
        raise HTTPException(status_code=401, detail="Google credential is invalid.")
    if claims.get("iss") not in _GOOGLE_ISSUERS:
        raise HTTPException(status_code=401, detail="Google token issuer is invalid.")
    if claims.get("aud") != app_settings.google_client_id:
        raise HTTPException(status_code=401, detail="Google token audience is invalid.")
    if claims.get("email_verified") is not True:
        raise HTTPException(status_code=403, detail="Google email is not verified.")
    subject = str(claims.get("sub") or "").strip()
    email = str(claims.get("email") or "").strip().lower()
    if not subject or len(subject) > 255 or not email or "@" not in email:
        raise HTTPException(status_code=401, detail="Google identity claims are incomplete.")
    allowed_domains = app_settings.auth_allowed_google_domains
    hosted_domain = str(claims.get("hd") or "").strip().lower()
    if allowed_domains and hosted_domain not in allowed_domains:
        raise HTTPException(
            status_code=403,
            detail="This Google Workspace domain is not allowed.",
        )
    return claims


def _proposed_person_id(subject: str) -> str:
    return str(uuid.uuid5(_ACCOUNT_NAMESPACE, f"google:{subject}"))


async def upsert_auth_account(claims: dict[str, Any]) -> str:
    subject = str(claims["sub"])
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
        await connection.execute(_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL)
        row = await connection.fetchrow(
            _UPSERT_AUTH_ACCOUNT_SQL,
            subject,
            _proposed_person_id(subject),
            str(claims["email"]).strip().lower(),
            str(claims.get("name") or claims["email"]).strip()[:200],
            str(claims.get("picture") or "")[:2048],
            str(claims.get("hd") or "").strip().lower()[:255],
        )
    finally:
        await connection.close()
    if row is None or not str(row["person_id"]).strip():
        raise RuntimeError("Google account mapping did not return a person_id")
    return str(row["person_id"])


async def initialize_auth_schema() -> None:
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
        await connection.execute(_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL)
    finally:
        await connection.close()


def _csrf_cookie_options() -> dict[str, Any]:
    return {
        "max_age": _LOGIN_CSRF_TTL_SECONDS,
        "httponly": True,
        "secure": session_config.secure_cookie,
        "samesite": "lax",
        "path": "/",
    }


@router.get("/config")
async def auth_config() -> JSONResponse:
    csrf_token = secrets.token_urlsafe(32)
    response = JSONResponse(
        {
            "google_enabled": google_auth_configured(),
            "google_client_id": (
                app_settings.google_client_id if google_auth_configured() else ""
            ),
            "auth_required": app_settings.auth_required,
            "demo_login_enabled": app_settings.auth_allow_demo_login,
            "csrf_token": csrf_token,
        }
    )
    response.set_cookie(
        key=_LOGIN_CSRF_COOKIE,
        value=csrf_token,
        **_csrf_cookie_options(),
    )
    return response


@router.post("/google")
async def google_login(
    payload: GoogleCredentialRequest,
    request: Request,
) -> JSONResponse:
    if not google_auth_configured():
        raise HTTPException(
            status_code=503,
            detail="Google authentication is not configured.",
        )
    cookie_csrf = request.cookies.get(_LOGIN_CSRF_COOKIE, "")
    if not cookie_csrf or not hmac.compare_digest(cookie_csrf, payload.csrf_token):
        raise HTTPException(status_code=403, detail="Login CSRF validation failed.")
    claims = await verify_google_credential(payload.credential)
    try:
        person_id = await upsert_auth_account(claims)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Account storage is unavailable. Try again shortly.",
        ) from exc

    user = AuthenticatedUser(
        subject=str(claims["sub"]),
        person_id=person_id,
        email=str(claims["email"]).strip().lower(),
        name=str(claims.get("name") or claims["email"]).strip()[:200],
        picture=str(claims.get("picture") or "")[:1024],
        hosted_domain=str(claims.get("hd") or "").strip().lower()[:255],
    )
    try:
        token, session_user = create_session_token(user, session_config)
    except SessionError as exc:
        raise HTTPException(
            status_code=503,
            detail="Authentication session signing is not configured.",
        ) from exc
    response = JSONResponse(
        {
            "status": "authenticated",
            "user": session_user.public_dict(),
            "csrf_token": session_user.csrf_token,
            "expires_at": session_user.expires_at,
        }
    )
    set_session_cookie(response, token, session_config)
    response.delete_cookie(
        key=_LOGIN_CSRF_COOKIE,
        httponly=True,
        secure=session_config.secure_cookie,
        samesite="lax",
        path="/",
    )
    return response


@router.get("/me")
async def auth_me(request: Request) -> dict[str, Any]:
    user = get_authenticated_user(request, session_config, required=False)
    if user is None:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": user.public_dict(),
        "csrf_token": user.csrf_token,
        "expires_at": user.expires_at,
    }


@router.post("/logout")
async def auth_logout(request: Request) -> JSONResponse:
    user = get_authenticated_user(request, session_config, required=False)
    if user is not None:
        supplied_csrf = request.headers.get("x-csrf-token", "")
        if not supplied_csrf or not hmac.compare_digest(
            supplied_csrf,
            user.csrf_token,
        ):
            raise HTTPException(status_code=403, detail="CSRF validation failed.")
    response = JSONResponse({"status": "signed_out"})
    clear_session_cookie(response, session_config)
    response.delete_cookie(
        key=_LOGIN_CSRF_COOKIE,
        httponly=True,
        secure=session_config.secure_cookie,
        samesite="lax",
        path="/",
    )
    return response
