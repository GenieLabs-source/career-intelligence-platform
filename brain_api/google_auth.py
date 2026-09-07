from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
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
    provider_subject_person_id,
    set_session_cookie,
)
from settings import settings as app_settings

from .privacy_erasure import person_is_erased, person_write_allowed


router = APIRouter(prefix="/auth", tags=["Authentication"])
session_config = SessionConfig.from_settings(app_settings)

_LOGIN_CSRF_COOKIE = "job_genie_login_csrf"
_LOGIN_CSRF_TTL_SECONDS = 600
_GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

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
        deactivated_at TIMESTAMPTZ,
        PRIMARY KEY (provider, provider_subject)
    )
"""

# Existing deployments predate the column, and CREATE TABLE IF NOT EXISTS will
# not add it to a table that is already there.
_ADD_DEACTIVATED_AT_SQL = """
    ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS deactivated_at TIMESTAMPTZ
"""

_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS auth_accounts_email_idx ON auth_accounts (email)
"""

_EXISTING_PROVIDER_IDENTITY_SQL = """
    SELECT person_id FROM auth_accounts
    WHERE provider = $1 AND provider_subject = $2
"""

# The same human, arriving through a different door. Matched on the verified
# email only - an unverified one would let anybody register a second provider
# against someone else's address and inherit their profile.
_EXISTING_PERSON_BY_EMAIL_SQL = """
    SELECT person_id FROM auth_accounts
    WHERE lower(email) = lower($1) AND deactivated_at IS NULL
    ORDER BY created_at ASC
    LIMIT 1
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
    VALUES ($7, $1, $2, $3, $4, $5, $6)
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
    configured = (
        session_config.configured
        and bool(client_id)
        and "YOUR_CLIENT_ID" not in client_id
        and client_id.endswith(".apps.googleusercontent.com")
    )
    environment = os.environ.get("BRAIN_ENV", "development").strip().lower()
    if environment in {"staging", "production"}:
        return bool(
            configured
            and session_config.required
            and session_config.secure_cookie
        )
    return configured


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


def _proposed_person_id(subject: str, provider: str = "google") -> str:
    return provider_subject_person_id(provider, subject)


async def _person_id_for_login(
    connection: Any,
    *,
    provider: str,
    subject: str,
    email: str,
) -> str:
    """The profile this sign-in belongs to.

    A person_id is derived from the provider and its subject, so the same
    person arriving through a second provider would derive a different one and
    be handed a new, empty profile - their roles, skills and history still
    sitting under the identity they first signed up with. The table has always
    been keyed on (provider, provider_subject) precisely so one person can hold
    several sign-ins; nothing was choosing the person for them.

    Order matters. This exact sign-in keeps whatever it already had, so no
    existing account can be moved by this. Otherwise a verified email that is
    already known attaches to the profile behind it. Only then is a new
    identity minted.

    The email must be verified by the provider before this is called. Matching
    on an unverified one would let anyone register a second provider against
    somebody else's address and inherit their profile.
    """
    row = await connection.fetchrow(
        _EXISTING_PROVIDER_IDENTITY_SQL, provider, subject,
    )
    if row and str(row["person_id"]).strip():
        return str(row["person_id"])

    clean_email = str(email or "").strip().lower()
    if clean_email:
        row = await connection.fetchrow(_EXISTING_PERSON_BY_EMAIL_SQL, clean_email)
        if row and str(row["person_id"]).strip():
            return str(row["person_id"])

    return _proposed_person_id(subject, provider)


async def _ensure_login_allowed(person_id: str) -> None:
    """Let a deleted account back in, because deletion is a soft delete now.

    The lift has to happen HERE, before the refusal. It used to run in
    google_login after upsert_auth_account returned - but upsert_auth_account
    calls this function first, so the 410 was raised before the lift could ever
    execute and every deleted account stayed permanently locked out. The soft
    delete was unreachable for exactly the people it was written for.

    Nothing is restored: the Career DNA and uploaded files were deleted when
    the account was. Signing in is the deliberate act that clears the barrier
    so a fresh profile can be built.
    """
    try:
        erased = await person_is_erased(person_id)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Account privacy status is temporarily unavailable.",
        ) from exc
    if not erased:
        return

    try:
        from .career_dna_client import reactivate_person

        await reactivate_person(person_id)
        erased = await person_is_erased(person_id)
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger("brain_api.auth").warning(
            "reactivation_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Your account could not be restored just now. Please retry.",
        ) from exc

    if erased:
        raise HTTPException(
            status_code=410,
            detail="This account was erased and cannot be reactivated.",
        )


async def upsert_auth_account(
    claims: dict[str, Any],
    *,
    provider: str = "google",
) -> str:
    subject = str(claims["sub"])
    email = str(claims["email"]).strip().lower()
    await _ensure_login_allowed(_proposed_person_id(subject, provider))

    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        async with connection.transaction():
            await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
            await connection.execute(_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL)
            proposed_person_id = await _person_id_for_login(
                connection, provider=provider, subject=subject, email=email,
            )
            if not await person_write_allowed(connection, proposed_person_id):
                raise HTTPException(
                    status_code=410,
                    detail="This account was erased and cannot be reactivated.",
                )
            row = await connection.fetchrow(
                _UPSERT_AUTH_ACCOUNT_SQL,
                subject,
                proposed_person_id,
                email,
                str(claims.get("name") or claims["email"]).strip()[:200],
                str(claims.get("picture") or "")[:2048],
                str(claims.get("hd") or "").strip().lower()[:255],
                provider,
            )
    finally:
        await connection.close()
    if row is None or not str(row["person_id"]).strip():
        raise RuntimeError("Sign-in account mapping did not return a person_id")
    person_id = str(row["person_id"])
    await _ensure_login_allowed(person_id)
    return person_id


async def deactivate_auth_account(person_id: str) -> None:
    """Mark the sign-in record deactivated, keeping the row.

    Deleting it would strand the subscription and audit history that reference
    this person, and would mean a returning customer arrives as a stranger. The
    Career DNA and the uploaded resume are wiped regardless - this is only the
    identity.
    """
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
        await connection.execute(_ADD_DEACTIVATED_AT_SQL)
        await connection.execute(
            "UPDATE auth_accounts SET deactivated_at = now(), updated_at = now() "
            "WHERE person_id = $1",
            person_id,
        )
    finally:
        await connection.close()


async def reactivate_auth_account(person_id: str) -> bool:
    """Clear the deactivation on sign-in. True if the account had been deleted.

    No DDL here: this runs on every sign-in, and initialize_auth_schema has
    already created the table and added the column at startup. Issuing
    CREATE TABLE / ALTER TABLE per login would take locks on the hot path for
    nothing.
    """
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        row = await connection.fetchval(
            "UPDATE auth_accounts SET deactivated_at = NULL, updated_at = now() "
            "WHERE person_id = $1 AND deactivated_at IS NOT NULL "
            "RETURNING person_id",
            person_id,
        )
        return row is not None
    finally:
        await connection.close()


async def initialize_auth_schema() -> None:
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
        await connection.execute(_ADD_DEACTIVATED_AT_SQL)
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
    environment = os.environ.get("BRAIN_ENV", "development").strip().lower()
    demo_login_enabled = app_settings.auth_allow_demo_login or (
        environment == "development" and not app_settings.auth_required
    )
    response = JSONResponse(
        {
            "google_enabled": google_auth_configured(),
            "google_client_id": (
                app_settings.google_client_id if google_auth_configured() else ""
            ),
            "auth_required": app_settings.auth_required,
            "demo_login_enabled": demo_login_enabled,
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
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Account storage is unavailable. Try again shortly.",
        ) from exc

    # The erasure barrier is lifted in _ensure_login_allowed, which runs inside
    # upsert_auth_account before it can refuse. This clears the deactivation
    # flag on the sign-in row, which that path does not touch.
    try:
        await reactivate_auth_account(person_id)
    except Exception as exc:  # a failed flag clear must not block signing in
        logging.getLogger("brain_api.auth").warning(
            "reactivation_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )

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
            "authenticated": True,
            "person_id": session_user.person_id,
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
    user = (
        get_authenticated_user(request, session_config, required=False)
        if google_auth_configured()
        else None
    )
    if user is None:
        has_release_identity = (
            request.headers.get("authorization", "").startswith("Bearer ")
            or bool(request.headers.get("x-person-id", "").strip())
        )
        if not has_release_identity:
            raise HTTPException(
                status_code=401,
                detail="authenticated principal is required",
            )
        # Preserve the release OIDC/development introspection contract when no
        # Google browser session is present.
        from .auth import AUTH_ENABLED, current_principal

        principal = await current_principal(request)
        if principal is None:
            return {"authenticated": False}
        await _ensure_login_allowed(principal.subject)
        public_user = {
            "person_id": principal.subject,
            "email": principal.email,
            "name": principal.name,
        }
        return {
            "authenticated": True,
            "person_id": principal.subject,
            "user": public_user,
            "auth_enabled": AUTH_ENABLED,
            "auth_type": "oidc" if AUTH_ENABLED else "development",
            "roles": sorted(principal.roles),
        }
    await _ensure_login_allowed(user.person_id)
    return {
        "authenticated": True,
        "person_id": user.person_id,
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
