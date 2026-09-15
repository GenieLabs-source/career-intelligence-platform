from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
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

from .privacy_erasure import (
    PersonIdentitySupersededError,
    person_erasure_hash,
    person_identity_epoch,
    person_is_erased,
    person_write_allowed,
)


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
        password_hash TEXT,
        password_updated_at TIMESTAMPTZ,
        email_verified BOOLEAN NOT NULL DEFAULT FALSE,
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

# Email/password sign-in stores its Argon2id hash on the same row shape as a
# Google identity. email_verified records whether a provider vouched for the
# address: Google always has, a typed address never has until a verification
# flow exists. Only a verified address may join an existing profile.
_ADD_PASSWORD_AUTH_COLUMNS_SQL = (
    "ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS password_hash TEXT",
    "ALTER TABLE auth_accounts "
    "ADD COLUMN IF NOT EXISTS password_updated_at TIMESTAMPTZ",
    "ALTER TABLE auth_accounts "
    "ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE",
)

# Rows written before the column existed were all Google sign-ins, and Google
# only ever issued a credential for a verified address.
_MARK_GOOGLE_EMAILS_VERIFIED_SQL = """
    UPDATE auth_accounts
       SET email_verified = TRUE
     WHERE provider = 'google'
       AND NOT email_verified
"""

# One live password account per address. Partial so a deleted account keeps
# its retained row and the person can sign up again with the same email.
_CREATE_PASSWORD_EMAIL_INDEX_SQL = """
    CREATE UNIQUE INDEX IF NOT EXISTS auth_accounts_password_email_active_idx
        ON auth_accounts (lower(email))
     WHERE provider = 'password' AND deactivated_at IS NULL
"""

_EXISTING_PROVIDER_IDENTITY_SQL = """
    SELECT person_id FROM auth_accounts
    WHERE provider = $1 AND provider_subject = $2
"""

# The same human, arriving through a different door. Matched on the verified
# email only - an unverified one would let anybody register a second provider
# against someone else's address and inherit their profile. That is why the
# row on file must be verified too: a password account created with somebody
# else's address must never become the profile their later Google sign-in
# lands in.
_EXISTING_PERSON_BY_EMAIL_SQL = """
    SELECT person_id FROM auth_accounts
    WHERE lower(email) = lower($1)
      AND deactivated_at IS NULL
      AND email_verified
    ORDER BY created_at ASC
    LIMIT 1
"""

_AUTH_ACCOUNT_DEACTIVATED_SQL = """
    SELECT deactivated_at IS NOT NULL
      FROM auth_accounts
     WHERE person_id = $1
"""

_DELETION_RETRY_ALLOWED_SQL = """
    SELECT
      EXISTS (
        SELECT 1
          FROM privacy_erasure_tombstones
         WHERE subject_id_hash = $1
      )
      AND EXISTS (
        SELECT 1
          FROM auth_accounts
         WHERE person_id = $2
           AND deactivated_at IS NULL
      )
"""

_REACTIVATE_AUTH_ACCOUNT_SQL = """
    UPDATE auth_accounts
       SET deactivated_at = NULL,
           updated_at = clock_timestamp()
     WHERE person_id = $1
       AND deactivated_at IS NOT NULL
    RETURNING person_id
"""

_SET_REACTIVATION_BEARER_CUTOFF_SQL = """
    UPDATE privacy_identity_epochs
       SET updated_at = clock_timestamp()
     WHERE subject_id_hash = $1
    RETURNING subject_id_hash
"""

_UPSERT_AUTH_ACCOUNT_SQL = """
    INSERT INTO auth_accounts (
        provider,
        provider_subject,
        person_id,
        email,
        display_name,
        picture_url,
        hosted_domain,
        email_verified
    )
    VALUES ($7, $1, $2, $3, $4, $5, $6, TRUE)
    ON CONFLICT (provider, provider_subject) DO UPDATE
    SET email = EXCLUDED.email,
        display_name = EXCLUDED.display_name,
        picture_url = EXCLUDED.picture_url,
        hosted_domain = EXCLUDED.hosted_domain,
        email_verified = TRUE,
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


def _password_hashing_available() -> bool:
    try:
        import argon2  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def password_auth_configured() -> bool:
    """Whether email/password sign-up and sign-in may be offered.

    A Google Workspace domain allowlist turns it off: the allowlist is
    enforced on Google's hosted-domain claim, and a typed email address cannot
    prove membership of anything. Production additionally needs the same
    required-and-secure session policy Google sign-in needs.
    """
    if not getattr(app_settings, "auth_password_enabled", False):
        return False
    if getattr(app_settings, "auth_allowed_google_domains", ()):
        return False
    if not session_config.configured or not _password_hashing_available():
        return False
    environment = os.environ.get("BRAIN_ENV", "development").strip().lower()
    if environment in {"staging", "production"}:
        return bool(session_config.required and session_config.secure_cookie)
    return True


def browser_session_configured() -> bool:
    """Whether any sign-in method can mint the shared browser session."""
    return google_auth_configured() or password_auth_configured()


def _account_reactivation_enabled() -> bool:
    """Rollout gate for lifting deletion barriers.

    Identity epochs only protect writes made by workers that understand them.
    Keep reactivation disabled by default while a release rolls, then enable it
    in a follow-up task-definition deployment after all old workers drain.
    """
    return os.environ.get("ACCOUNT_REACTIVATION_ENABLED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def session_identity_is_current(user: AuthenticatedUser) -> bool:
    """Reject a signed browser session from an earlier account lifetime.

    A session minted by a sign-in method that has since been switched off is
    refused the same way: it is no longer a session this deployment honours.
    """
    if user.provider == "password" and not password_auth_configured():
        return False
    try:
        current_epoch = await person_identity_epoch(user.person_id)
    except PersonIdentitySupersededError:
        return False
    return current_epoch == user.identity_epoch


@asynccontextmanager
async def account_lifecycle_guard(person_id: str):
    """Serialize cross-service deletion and reactivation for one identity."""
    connection = await asyncpg.connect(_asyncpg_dsn())
    locked = False
    try:
        await connection.execute(
            "SELECT pg_advisory_lock("
            "hashtextextended('account-lifecycle:' || $1, 0))",
            person_id,
        )
        locked = True
        yield
    finally:
        try:
            if locked:
                await connection.execute(
                    "SELECT pg_advisory_unlock("
                    "hashtextextended('account-lifecycle:' || $1, 0))",
                    person_id,
                )
        finally:
            await connection.close()


async def deletion_retry_session_is_allowed(
    request: Request,
    user: AuthenticatedUser,
) -> bool:
    """Let an invalidated cookie finish only its own in-progress deletion.

    Career establishes the tombstone and advances the epoch before Brain erases
    every remaining store. If a later component fails, the browser must be able
    to retry the same DELETE even though its cookie now belongs to the prior
    epoch. The durable tombstone distinguishes that case from a stale cookie
    replayed after the account has been reactivated.
    """
    if request.method != "DELETE":
        return False
    prefix = "/user/"
    path = request.url.path
    if not path.startswith(prefix):
        return False
    requested_person_id = path.removeprefix(prefix)
    if not requested_person_id or "/" in requested_person_id:
        return False
    if not hmac.compare_digest(requested_person_id, user.person_id):
        return False
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        allowed = await connection.fetchval(
            _DELETION_RETRY_ALLOWED_SQL,
            person_erasure_hash(user.person_id),
            user.person_id,
        )
        return allowed is True
    finally:
        await connection.close()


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


async def _auth_account_deactivated(person_id: str) -> bool:
    """Whether the retained identity proves account deletion completed."""
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        value = await connection.fetchval(
            _AUTH_ACCOUNT_DEACTIVATED_SQL,
            person_id,
        )
        return value is True
    finally:
        await connection.close()


async def _ensure_login_allowed(
    person_id: str,
    *,
    allow_reactivation: bool = False,
) -> None:
    """Refuse erased identities, or explicitly reactivate a completed deletion.

    A valid cookie or bearer token is not a request to recreate an account.
    Only the fresh Google credential flow opts into reactivation.  The retained
    auth row is the durable completion signal: it is marked deactivated only
    after object, Redis, Postgres and Career DNA deletion all succeed.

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
    if not allow_reactivation:
        if erased:
            raise HTTPException(
                status_code=410,
                detail="This account was erased. Sign in again to start over.",
            )
        try:
            deactivated = await _auth_account_deactivated(person_id)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="Account privacy status is temporarily unavailable.",
            ) from exc
        if deactivated:
            raise HTTPException(
                status_code=410,
                detail="This account was erased. Sign in again to start over.",
            )
        return

    try:
        from .career_dna_client import reactivate_person
        from .entitlements.usage import (
            finalize_person_reactivation,
            prepare_person_reactivation,
        )

        async with account_lifecycle_guard(person_id):
            # Re-read under the same orchestration lock held by account DELETE.
            # This closes the middleware-check/use window where a deletion
            # retry and a fresh credential could otherwise cross lifetimes.
            erased = await person_is_erased(person_id)
            deactivated = await _auth_account_deactivated(person_id)
            if not deactivated:
                if not erased:
                    return
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Account deletion has not completed. Retry deletion or "
                        "contact support before signing in again."
                    ),
                )
            if not _account_reactivation_enabled():
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Account reactivation is temporarily unavailable while "
                        "a privacy-safety update completes. Please retry later."
                    ),
                )

            # A prior login attempt may have lifted the Postgres barrier before
            # it crashed, so the retained deactivation flag intentionally
            # triggers this entire idempotent repair even when person_is_erased
            # is false. Brain's marker remains set throughout Career cleanup.
            await prepare_person_reactivation(person_id)
            await reactivate_person(person_id)
            await finalize_person_reactivation(person_id)
            # Clear the retained completion flag only after both services have
            # removed their barriers, and while deletion is still excluded by
            # the same lifecycle lock.  A later unconditional clear in the
            # login handler could otherwise race a DELETE and resurrect its
            # auth row after deletion completed.
            auth_clear_attempted = False
            try:
                auth_clear_attempted = True
                if not await reactivate_auth_account(person_id):
                    raise RuntimeError(
                        "deactivated auth account was not reactivated"
                    )
                erased = await person_is_erased(person_id)
                deactivated = await _auth_account_deactivated(person_id)
                if erased or deactivated:
                    raise RuntimeError(
                        "reactivation did not durably clear every privacy barrier"
                    )
            except BaseException:
                # Finalizing Brain removed its write-blocking marker. Restore
                # that marker before restoring the retained auth signal, and
                # do both while the lifecycle lock still excludes deletion and
                # another reactivation attempt. Each compensation is isolated
                # so one failure cannot prevent the other from being attempted;
                # the original reactivation failure is re-raised below.
                try:
                    await prepare_person_reactivation(person_id)
                except BaseException as compensation_exc:  # noqa: BLE001
                    logging.getLogger("brain_api.auth").error(
                        "reactivation_brain_barrier_compensation_failed "
                        "person_id=%s error_type=%s",
                        person_id,
                        type(compensation_exc).__name__,
                    )
                if auth_clear_attempted:
                    try:
                        await deactivate_auth_account(person_id)
                    except BaseException as compensation_exc:  # noqa: BLE001
                        logging.getLogger("brain_api.auth").error(
                            "reactivation_auth_compensation_failed "
                            "person_id=%s error_type=%s",
                            person_id,
                            type(compensation_exc).__name__,
                        )
                raise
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
    reactivate_erased: bool = False,
) -> str:
    subject = str(claims["sub"])
    email = str(claims["email"]).strip().lower()

    # Resolve the retained mapping before deciding which privacy barrier to
    # lift. Legacy/imported provider rows are allowed to use a person_id that
    # differs from today's deterministic proposal; checking only the proposal
    # strands exactly those deleted accounts on fresh sign-in.
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        async with connection.transaction():
            await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
            await connection.execute(_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL)
            resolved_person_id = await _person_id_for_login(
                connection, provider=provider, subject=subject, email=email,
            )
    finally:
        await connection.close()

    await _ensure_login_allowed(
        resolved_person_id,
        allow_reactivation=reactivate_erased,
    )

    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        async with connection.transaction():
            current_person_id = await _person_id_for_login(
                connection, provider=provider, subject=subject, email=email,
            )
            if current_person_id != resolved_person_id:
                raise HTTPException(
                    status_code=409,
                    detail="Account mapping changed during sign-in. Please retry.",
                )
            if not await person_write_allowed(connection, resolved_person_id):
                raise HTTPException(
                    status_code=410,
                    detail="This account was erased and cannot be reactivated.",
                )
            row = await connection.fetchrow(
                _UPSERT_AUTH_ACCOUNT_SQL,
                subject,
                resolved_person_id,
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
    if not reactivate_erased:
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
        for statement in _ADD_PASSWORD_AUTH_COLUMNS_SQL:
            await connection.execute(statement)
        # A deleted account keeps its identity row but not its credential: the
        # hash is personal data with no remaining purpose, and a later sign-up
        # with the same address starts a fresh identity rather than reviving
        # this one.
        await connection.execute(
            "UPDATE auth_accounts SET deactivated_at = now(), updated_at = now(), "
            "password_hash = NULL, password_updated_at = NULL "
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
        async with connection.transaction():
            row = await connection.fetchval(
                _REACTIVATE_AUTH_ACCOUNT_SQL,
                person_id,
            )
            if row is None:
                return False
            cutoff = await connection.fetchval(
                _SET_REACTIVATION_BEARER_CUTOFF_SQL,
                person_erasure_hash(person_id),
            )
            if cutoff is None:
                # Clearing deactivated_at without a retained epoch would make
                # every previously issued bearer indistinguishable from the
                # new account lifetime. Raising inside the transaction rolls
                # the auth update back and keeps the identity fail-closed.
                raise RuntimeError(
                    "reactivation identity epoch is missing"
                )
        return True
    finally:
        await connection.close()


async def initialize_auth_schema() -> None:
    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)
        await connection.execute(_ADD_DEACTIVATED_AT_SQL)
        for statement in _ADD_PASSWORD_AUTH_COLUMNS_SQL:
            await connection.execute(statement)
        await connection.execute(_MARK_GOOGLE_EMAILS_VERIFIED_SQL)
        await connection.execute(_CREATE_AUTH_ACCOUNTS_EMAIL_INDEX_SQL)
        await connection.execute(_CREATE_PASSWORD_EMAIL_INDEX_SQL)
    finally:
        await connection.close()


async def profile_exists(person_id: str) -> bool | None:
    """Whether Brain already holds a coaching profile for this person.

    Returned with every sign-in so the browser can open the right page at
    once instead of asking again. None means the answer is not known right
    now; the page then falls back to looking the profile up itself, so a
    slow or unavailable read never blocks the sign-in that just succeeded.
    """
    from .coaching.db import connect

    try:
        connection = await asyncio.wait_for(connect(), timeout=2.0)
        try:
            value = await asyncio.wait_for(
                connection.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM profiles WHERE person_id = $1)",
                    person_id,
                ),
                timeout=2.0,
            )
        finally:
            await connection.close()
    except Exception:  # noqa: BLE001
        return None
    return bool(value)


def issue_browser_session(
    user: AuthenticatedUser,
    *,
    profile_exists: bool | None = None,
) -> JSONResponse:
    """Mint the shared session cookie for a verified sign-in of any kind."""
    try:
        token, session_user = create_session_token(user, session_config)
    except SessionError as exc:
        raise HTTPException(
            status_code=503,
            detail="Authentication session signing is not configured.",
        ) from exc
    payload: dict[str, Any] = {
        "status": "authenticated",
        "authenticated": True,
        "person_id": session_user.person_id,
        "user": session_user.public_dict(),
        "csrf_token": session_user.csrf_token,
        "expires_at": session_user.expires_at,
    }
    if profile_exists is not None:
        payload["profile_exists"] = profile_exists
    response = JSONResponse(payload)
    set_session_cookie(response, token, session_config)
    # The one-time login CSRF cookie has done its job; the session carries
    # its own token from here.
    response.delete_cookie(
        key=_LOGIN_CSRF_COOKIE,
        httponly=True,
        secure=session_config.secure_cookie,
        samesite="lax",
        path="/",
    )
    return response


def require_login_csrf(request: Request, supplied_token: str) -> None:
    """Double-submit check for the unauthenticated sign-in endpoints."""
    cookie_csrf = request.cookies.get(_LOGIN_CSRF_COOKIE, "")
    if not cookie_csrf or not hmac.compare_digest(cookie_csrf, supplied_token):
        raise HTTPException(status_code=403, detail="Login CSRF validation failed.")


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
            "password_enabled": password_auth_configured(),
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
    require_login_csrf(request, payload.csrf_token)
    claims = await verify_google_credential(payload.credential)
    try:
        person_id = await upsert_auth_account(claims, reactivate_erased=True)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Account storage is unavailable. Try again shortly.",
        ) from exc

    # _ensure_login_allowed performs cleanup, clears the retained auth flag,
    # and verifies the durable state while holding the lifecycle lock. Do not
    # clear the flag here: an ordinary active login can overlap DELETE.
    try:
        await _ensure_login_allowed(person_id)
        identity_epoch = await person_identity_epoch(person_id)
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

    user = AuthenticatedUser(
        subject=str(claims["sub"]),
        person_id=person_id,
        email=str(claims["email"]).strip().lower(),
        name=str(claims.get("name") or claims["email"]).strip()[:200],
        picture=str(claims.get("picture") or "")[:1024],
        hosted_domain=str(claims.get("hd") or "").strip().lower()[:255],
        identity_epoch=identity_epoch,
        provider="google",
    )
    return issue_browser_session(
        user,
        profile_exists=await profile_exists(person_id),
    )


@router.get("/me")
async def auth_me(request: Request) -> dict[str, Any]:
    user = (
        get_authenticated_user(request, session_config, required=False)
        if browser_session_configured()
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
    try:
        session_current = await session_identity_is_current(user)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Authentication privacy status is temporarily unavailable.",
        ) from exc
    if not session_current:
        response = JSONResponse(
            status_code=401,
            content={"detail": "Authentication session is no longer valid."},
        )
        clear_session_cookie(response, session_config)
        return response
    await _ensure_login_allowed(user.person_id)
    payload: dict[str, Any] = {
        "authenticated": True,
        "person_id": user.person_id,
        "user": user.public_dict(),
        "csrf_token": user.csrf_token,
        "expires_at": user.expires_at,
        "provider": user.provider,
    }
    profile_hint = await profile_exists(user.person_id)
    if profile_hint is not None:
        payload["profile_exists"] = profile_hint
    return payload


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
