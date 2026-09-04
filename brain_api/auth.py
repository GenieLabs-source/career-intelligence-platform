from __future__ import annotations

import hmac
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


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str]
    internal: bool = False
    email: str = ""
    name: str = ""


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
    environment = os.environ.get("BRAIN_ENV", "development").strip().lower()
    if environment not in {"staging", "production"}:
        return SESSION_CONFIG.configured
    client_id = str(app_settings.google_client_id or "")
    return bool(
        SESSION_CONFIG.configured
        and SESSION_CONFIG.required
        and SESSION_CONFIG.secure_cookie
        and client_id
        and "YOUR_CLIENT_ID" not in client_id
        and client_id.endswith(".apps.googleusercontent.com")
    )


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
