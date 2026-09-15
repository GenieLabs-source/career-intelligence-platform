from __future__ import annotations

import hmac
import math
import os
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request
from authn import (
    AuthenticatedUser,
    SessionConfig,
    SessionError,
    decode_session_token,
    internal_service_token,
    oidc_person_id,
)
from settings import settings as app_settings

from .privacy_erasure import person_erasure_hash

# Provider-neutral OIDC configuration. A complete configuration verifies the
# JWT signature, issuer, and audience before deriving person_id from `sub`.
AUTH_ISSUER = os.environ.get("AUTH_ISSUER", "").strip()
AUTH_JWKS_URL = os.environ.get("AUTH_JWKS_URL", "").strip()
AUTH_AUDIENCE = os.environ.get("AUTH_AUDIENCE", "").strip()
ENVIRONMENT = os.environ.get("BRAIN_ENV", "development").strip().lower()
AUTH_REQUIRED = ENVIRONMENT != "development"
AUTH_ENABLED = all((AUTH_ISSUER, AUTH_JWKS_URL, AUTH_AUDIENCE))
AUTH_PARTIALLY_CONFIGURED = any((AUTH_ISSUER, AUTH_JWKS_URL, AUTH_AUDIENCE))
INTERNAL_SHARED_SECRET = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
SESSION_CONFIG = SessionConfig.from_settings(app_settings)

_jwk_client = None


_BEARER_IDENTITY_CUTOFF_SQL = """
    SELECT
      COALESCE((
        SELECT identity_epoch
          FROM privacy_identity_epochs
         WHERE subject_id_hash = $1
      ), 0) AS identity_epoch,
      EXTRACT(EPOCH FROM (
        SELECT updated_at
          FROM privacy_identity_epochs
         WHERE subject_id_hash = $1
      )) AS identity_updated_at,
      EXISTS (
        SELECT 1
          FROM privacy_erasure_tombstones
         WHERE subject_id_hash = $1
      ) AS erased,
      EXISTS (
        SELECT 1
          FROM auth_accounts AS account
         WHERE account.person_id = $2
           AND (to_jsonb(account)->>'deactivated_at') IS NOT NULL
      ) AS deactivated
"""


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str]
    internal: bool = False
    email: str = ""
    name: str = ""


async def _require_current_bearer_identity(
    person_id: str,
    issued_at: Any,
    authenticated_at: Any = None,
    *,
    allow_deletion_retry: bool = False,
) -> None:
    """Reject bearer credentials from an earlier account lifetime.

    Epoch zero preserves pre-rollout providers that omitted ``iat``. Once a
    deletion advances the retained epoch, both the bearer and its upstream
    login must be strictly newer than the transition. Checking ``auth_time``
    prevents a pre-deletion refresh grant or provider SSO session from minting
    a superficially new access token. The strict boundary deliberately rejects
    an ambiguous same-second credential rather than admitting an old identity.
    """
    from .coaching.db import connect

    connection = None
    try:
        connection = await connect()
        row = await connection.fetchrow(
            _BEARER_IDENTITY_CUTOFF_SQL,
            person_erasure_hash(person_id),
            person_id,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Account identity status is temporarily unavailable.",
        ) from exc
    finally:
        if connection is not None:
            await connection.close()

    if row is None:
        raise HTTPException(
            status_code=503,
            detail="Account identity status is temporarily unavailable.",
        )
    erased = row["erased"]
    deactivated = row["deactivated"]
    if type(erased) is not bool or type(deactivated) is not bool:
        raise HTTPException(
            status_code=503,
            detail="Account identity status is temporarily unavailable.",
        )
    if erased:
        # A deletion advances the epoch before all stores are swept. The old
        # bearer may finish only that same destructive operation while the
        # tombstone remains and no completed Google deletion signal exists.
        # The caller computes this opt-in from the exact self-DELETE route.
        if allow_deletion_retry and not deactivated:
            return
        raise HTTPException(
            status_code=401,
            detail="Bearer token is no longer valid for this account identity.",
        )
    if deactivated:
        raise HTTPException(
            status_code=401,
            detail="Bearer token is no longer valid for this account identity.",
        )

    identity_epoch = row["identity_epoch"]
    if type(identity_epoch) is not int or identity_epoch < 0:
        raise HTTPException(
            status_code=503,
            detail="Account identity status is temporarily unavailable.",
        )
    if identity_epoch == 0:
        return

    cutoff = row["identity_updated_at"]
    try:
        cutoff_number = float(cutoff)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Account identity status is temporarily unavailable.",
        ) from exc
    if isinstance(cutoff, bool) or not math.isfinite(cutoff_number):
        raise HTTPException(
            status_code=503,
            detail="Account identity status is temporarily unavailable.",
        )
    timestamps = (issued_at, authenticated_at)
    if any(
        isinstance(timestamp, bool)
        or not isinstance(timestamp, (int, float))
        or not math.isfinite(float(timestamp))
        or float(timestamp) <= cutoff_number
        for timestamp in timestamps
    ):
        raise HTTPException(
            status_code=401,
            detail="Bearer token is no longer valid for this account identity.",
        )


def _is_exact_self_deletion_request(request: Request, person_id: str) -> bool:
    """Identify only the canonical destructive retry route for this subject."""
    if request.method != "DELETE":
        return False
    if request.scope.get("path") != f"/user/{person_id}":
        return False
    path_person_id = request.path_params.get("person_id")
    return path_person_id is None or path_person_id == person_id


def _public_identity_claim(
    claims: dict[str, Any],
    name: str,
    *,
    max_length: int,
) -> str:
    """Return a bounded OIDC identity claim, or no value for invalid input."""
    value = claims.get(name)
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_length]


def _google_session_allowed() -> bool:
    """Whether a browser session cookie may stand in for a bearer token.

    The name predates email/password sign-in; the cookie is the same one
    whichever method minted it. Production insists on the required-and-secure
    session policy and on at least one sign-in method being configured.
    """
    environment = os.environ.get("BRAIN_ENV", "development").strip().lower()
    if environment not in {"staging", "production"}:
        return SESSION_CONFIG.configured
    if not (
        SESSION_CONFIG.configured
        and SESSION_CONFIG.required
        and SESSION_CONFIG.secure_cookie
    ):
        return False
    client_id = str(app_settings.google_client_id or "")
    google_ready = bool(
        client_id
        and "YOUR_CLIENT_ID" not in client_id
        and client_id.endswith(".apps.googleusercontent.com")
    )
    password_ready = bool(
        getattr(app_settings, "auth_password_enabled", False)
        and not getattr(app_settings, "auth_allowed_google_domains", ())
    )
    return google_ready or password_ready


def _client():
    global _jwk_client
    if _jwk_client is None:
        import jwt

        _jwk_client = jwt.PyJWKClient(AUTH_JWKS_URL)
    return _jwk_client


def _claim_roles(claims: dict[str, Any]) -> frozenset[str]:
    roles: set[str] = set()
    for value in (claims.get("roles"), claims.get("groups")):
        if isinstance(value, str):
            roles.add(value)
        elif isinstance(value, list):
            roles.update(item for item in value if isinstance(item, str))

    realm_access = claims.get("realm_access")
    if isinstance(realm_access, dict):
        realm_roles = realm_access.get("roles")
        if isinstance(realm_roles, list):
            roles.update(item for item in realm_roles if isinstance(item, str))

    resource_access = claims.get("resource_access")
    if isinstance(resource_access, dict):
        for resource in resource_access.values():
            if not isinstance(resource, dict):
                continue
            resource_roles = resource.get("roles")
            if isinstance(resource_roles, list):
                roles.update(
                    item for item in resource_roles if isinstance(item, str)
                )

    return frozenset(
        role.strip().lower()
        for role in roles
        if role.strip()
    )


async def current_principal(request: Request) -> Principal | None:
    """
    Return the verified caller and role claims.

    A complete OIDC configuration verifies bearer JWTs. Only development with
    no OIDC configuration may use the local X-Person-Id fallback.
    """
    bearer_supplied = request.headers.get("authorization", "").startswith("Bearer ")
    if (
        not bearer_supplied
        and getattr(request.state, "auth_internal_service", False) is True
    ):
        return Principal(
            subject="internal",
            roles=frozenset({"internal"}),
            internal=True,
        )
    if not bearer_supplied:
        session_user = getattr(request.state, "auth_user", None)
        if not isinstance(session_user, AuthenticatedUser):
            session_token = request.cookies.get(SESSION_CONFIG.cookie_name, "")
            if session_token and SESSION_CONFIG.configured:
                try:
                    session_user = decode_session_token(
                        session_token,
                        SESSION_CONFIG,
                    )
                except SessionError as exc:
                    raise HTTPException(
                        status_code=401,
                        detail="invalid or expired authentication session",
                    ) from exc
        if isinstance(session_user, AuthenticatedUser) and _google_session_allowed():
            return Principal(
                subject=session_user.person_id,
                roles=frozenset({"candidate"}),
                email=session_user.email,
                name=session_user.name,
            )

    if not AUTH_ENABLED:
        if AUTH_REQUIRED or AUTH_PARTIALLY_CONFIGURED:
            raise HTTPException(
                status_code=503,
                detail="OIDC authentication is not fully configured",
            )
        person_id = request.headers.get("x-person-id", "").strip()
        if not person_id:
            return None
        return Principal(
            subject=person_id,
            roles=frozenset({"development"}),
        )

    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    import jwt

    token = header[7:]
    algorithms = [
        item.strip()
        for item in os.environ.get("AUTH_JWT_ALGORITHMS", "RS256").split(",")
        if item.strip()
    ] or ["RS256"]
    try:
        signing_key = _client().get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=algorithms,
            issuer=AUTH_ISSUER,
            audience=AUTH_AUDIENCE,
        )
        try:
            person_id = oidc_person_id(claims)
        except ValueError:
            raise HTTPException(status_code=401, detail="token has no subject")
        await _require_current_bearer_identity(
            person_id,
            claims.get("iat"),
            claims.get("auth_time"),
            allow_deletion_retry=_is_exact_self_deletion_request(
                request,
                person_id,
            ),
        )
        email = _public_identity_claim(claims, "email", max_length=320).lower()
        if "@" not in email:
            email = ""
        return Principal(
            subject=person_id,
            roles=_claim_roles(claims),
            email=email,
            name=_public_identity_claim(claims, "name", max_length=200),
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=401, detail="invalid bearer token") from exc


async def current_person(request: Request) -> str | None:
    principal = await current_principal(request)
    return principal.subject if principal is not None else None


def _valid_internal_request(request: Request) -> bool:
    if getattr(request.state, "auth_internal_service", False) is True:
        return True
    supplied = request.headers.get("x-brain-internal-secret", "")
    valid_release_secret = bool(
        INTERNAL_SHARED_SECRET
        and supplied
        and hmac.compare_digest(supplied, INTERNAL_SHARED_SECRET)
    )
    supplied_legacy_token = request.headers.get(
        "x-job-genie-service-token",
        "",
    )
    expected_legacy_token = internal_service_token(SESSION_CONFIG)
    valid_legacy_token = bool(
        expected_legacy_token
        and supplied_legacy_token
        and hmac.compare_digest(
            supplied_legacy_token,
            expected_legacy_token,
        )
    )
    return valid_release_secret or valid_legacy_token


async def require_authenticated(
    request: Request,
    *,
    allow_internal: bool = False,
) -> Principal:
    """Require a verified end-user principal or an explicitly allowed service."""
    if allow_internal and _valid_internal_request(request):
        return Principal(
            subject="internal",
            roles=frozenset({"internal"}),
            internal=True,
        )

    principal = await current_principal(request)
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail="authenticated principal is required",
        )
    return principal


async def require_owner(
    request: Request,
    person_id: str,
    *,
    allow_internal: bool = False,
) -> str:
    """Require the authenticated actor to own a person-scoped resource."""
    if allow_internal and _valid_internal_request(request):
        return person_id

    principal = await require_authenticated(request)
    if principal.subject != person_id:
        raise HTTPException(status_code=403, detail="resource belongs to another user")
    return principal.subject


def _privileged_roles() -> frozenset[str]:
    configured = (
        os.environ.get("BRAIN_PRIVILEGED_ROLES", "").strip()
        or os.environ.get("CAREER_DNA_PRIVILEGED_ROLES", "").strip()
        or "brain_admin,career_dna_admin,recruiter"
    )
    return frozenset(
        role.strip().lower()
        for role in configured.split(",")
        if role.strip()
    )


async def require_recruiter(request: Request) -> Principal:
    """Require a trusted service or configured recruiter/admin OIDC role."""
    if _valid_internal_request(request):
        return Principal(
            subject="internal",
            roles=frozenset({"internal"}),
            internal=True,
        )

    principal = await require_authenticated(request)
    if "development" in principal.roles or principal.roles.intersection(
        _privileged_roles()
    ):
        return principal
    raise HTTPException(status_code=403, detail="privileged recruiter role required")


def require_internal(request: Request) -> None:
    """Protect scheduler/provider callbacks that have no end-user bearer token."""
    if _valid_internal_request(request):
        return
    if AUTH_REQUIRED or INTERNAL_SHARED_SECRET:
        raise HTTPException(status_code=401, detail="invalid internal credential")
