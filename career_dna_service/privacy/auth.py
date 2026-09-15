from __future__ import annotations

import hmac
import hashlib
import math
import os
from dataclasses import dataclass
from typing import Any, Iterable

from fastapi import HTTPException, Request
from authn import (
    AuthenticatedUser,
    SessionConfig,
    SessionError,
    decode_session_token,
    oidc_person_id,
)
from settings import settings as app_settings

_jwk_clients: dict[str, Any] = {}
_session_config = SessionConfig.from_settings(app_settings)


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str]
    internal: bool = False
    bearer: bool = False
    bearer_issued_at: Any = None
    bearer_authenticated_at: Any = None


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


async def _require_current_bearer_identity(principal: Principal) -> None:
    """Reject an OIDC bearer from an earlier account lifetime."""
    if not principal.bearer:
        return

    connection = None
    try:
        import asyncpg

        connection = await asyncpg.connect(_asyncpg_dsn())
        row = await connection.fetchrow(
            _BEARER_IDENTITY_CUTOFF_SQL,
            _person_erasure_hash(principal.subject),
            principal.subject,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Career DNA identity status is unavailable",
        ) from exc
    finally:
        if connection is not None:
            await connection.close()

    if row is None:
        raise HTTPException(
            status_code=503,
            detail="Career DNA identity status is unavailable",
        )
    erased = row["erased"]
    deactivated = row["deactivated"]
    if type(erased) is not bool or type(deactivated) is not bool:
        raise HTTPException(
            status_code=503,
            detail="Career DNA identity status is unavailable",
        )
    if erased or deactivated:
        raise HTTPException(
            status_code=401,
            detail="Bearer token is no longer valid for this account identity.",
        )

    identity_epoch = row["identity_epoch"]
    if type(identity_epoch) is not int or identity_epoch < 0:
        raise HTTPException(
            status_code=503,
            detail="Career DNA identity status is unavailable",
        )
    if identity_epoch == 0:
        return

    cutoff = row["identity_updated_at"]
    try:
        cutoff_number = float(cutoff)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Career DNA identity status is unavailable",
        ) from exc
    if isinstance(cutoff, bool) or not math.isfinite(cutoff_number):
        raise HTTPException(
            status_code=503,
            detail="Career DNA identity status is unavailable",
        )
    timestamps = (
        principal.bearer_issued_at,
        principal.bearer_authenticated_at,
    )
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


def _environment() -> str:
    return os.environ.get(
        "CAREER_DNA_ENV",
        os.environ.get("BRAIN_ENV", "development"),
    ).strip().lower()


def _auth_policy() -> str:
    configured = os.environ.get("CAREER_DNA_AUTH_POLICY", "").strip().lower()
    if configured:
        return configured
    return "hybrid" if _environment() in {"staging", "production"} else "development"


def google_session_configured() -> bool:
    client_id = str(app_settings.google_client_id or "")
    configured = (
        _session_config.configured
        and bool(client_id)
        and "YOUR_CLIENT_ID" not in client_id
        and client_id.endswith(".apps.googleusercontent.com")
    )
    if _environment() in {"staging", "production"}:
        return bool(
            configured
            and _session_config.required
            and _session_config.secure_cookie
        )
    return configured


def password_session_configured() -> bool:
    """Mirror of Brain's password_auth_configured, minus the hashing library.

    Career DNA never hashes a password; it only has to know whether a session
    minted by email/password sign-in is one this deployment honours.
    """
    if not getattr(app_settings, "auth_password_enabled", False):
        return False
    if getattr(app_settings, "auth_allowed_google_domains", ()):
        return False
    if not _session_config.configured:
        return False
    if _environment() in {"staging", "production"}:
        return bool(_session_config.required and _session_config.secure_cookie)
    return True


def browser_session_configured() -> bool:
    """Whether any sign-in method can mint the shared browser session."""
    return google_session_configured() or password_session_configured()


def _google_session_allowed() -> bool:
    if _environment() not in {"staging", "production"}:
        return _session_config.configured
    return browser_session_configured()


def auth_readiness() -> dict[str, Any]:
    """Describe whether the selected Career DNA authentication policy can run."""
    environment = _environment()
    policy = _auth_policy()
    oidc_env = {
        "AUTH_ISSUER": bool(os.environ.get("AUTH_ISSUER", "").strip()),
        "AUTH_JWKS_URL": bool(os.environ.get("AUTH_JWKS_URL", "").strip()),
        "AUTH_AUDIENCE": bool(os.environ.get("AUTH_AUDIENCE", "").strip()),
    }
    missing = [name for name, configured in oidc_env.items() if not configured]
    production = environment in {"staging", "production"}
    oidc_ready = not missing
    session_ready = browser_session_configured()

    if policy == "oidc":
        ready = oidc_ready
        detail = "configured" if ready else "oidc_configuration_incomplete"
    elif policy == "session":
        ready = session_ready
        detail = "configured" if ready else "google_session_configuration_incomplete"
    elif policy == "hybrid":
        ready = oidc_ready or session_ready
        detail = "configured" if ready else "authentication_configuration_incomplete"
    elif policy in {"development", "test"}:
        ready = not production
        detail = (
            "development_policy"
            if ready
            else "development_policy_forbidden_in_production"
        )
    else:
        ready = False
        detail = "invalid_auth_policy"

    return {
        "ready": ready,
        "policy": policy,
        "environment": environment,
        "detail": detail,
        "oidc": {
            "configured": oidc_ready,
            "required_env": oidc_env,
            "missing_env": missing,
        },
        "google_session": {
            "configured": google_session_configured(),
        },
        "password_session": {
            "configured": password_session_configured(),
        },
    }


def _jwk_client(jwks_url: str):
    client = _jwk_clients.get(jwks_url)
    if client is None:
        import jwt

        client = jwt.PyJWKClient(jwks_url)
        _jwk_clients[jwks_url] = client
    return client


def _internal_principal(request: Request | None) -> Principal | None:
    if request is None:
        return None
    if getattr(request.state, "auth_internal_service", False) is True:
        return Principal(subject="internal", roles=frozenset({"internal"}), internal=True)
    expected = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
    supplied = request.headers.get("x-brain-internal-secret", "")
    if expected and supplied and hmac.compare_digest(supplied, expected):
        return Principal(subject="internal", roles=frozenset({"internal"}), internal=True)
    return None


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
    return frozenset(roles)


def _oidc_principal(request: Request) -> Principal:
    issuer = os.environ.get("AUTH_ISSUER", "").strip()
    jwks_url = os.environ.get("AUTH_JWKS_URL", "").strip()
    audience = os.environ.get("AUTH_AUDIENCE", "").strip()
    if not all((issuer, jwks_url, audience)):
        raise HTTPException(
            status_code=503,
            detail="Career DNA OIDC authentication is not fully configured",
        )

    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")

    import jwt

    algorithms = [
        item.strip()
        for item in os.environ.get("AUTH_JWT_ALGORITHMS", "RS256").split(",")
        if item.strip()
    ]
    try:
        token = header[7:]
        signing_key = _jwk_client(jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=algorithms,
            issuer=issuer,
            audience=audience,
        )
    except Exception as exc:
        raise HTTPException(status_code=401, detail="invalid bearer token") from exc

    try:
        subject = oidc_person_id(claims)
    except ValueError:
        raise HTTPException(status_code=401, detail="token has no subject")
    return Principal(
        subject=subject,
        roles=_claim_roles(claims),
        bearer=True,
        bearer_issued_at=claims.get("iat"),
        bearer_authenticated_at=claims.get("auth_time"),
    )


def _development_principal(
    request: Request | None,
    requested_person_id: str,
) -> Principal:
    if _environment() in {"staging", "production"}:
        raise HTTPException(
            status_code=503,
            detail="development authentication policy is forbidden in this environment",
        )
    actor = request.headers.get("x-person-id", "").strip() if request else ""
    return Principal(
        subject=actor or requested_person_id,
        roles=frozenset({"development"}),
    )


def _principal(request: Request | None, requested_person_id: str) -> Principal:
    internal = _internal_principal(request)
    if internal is not None:
        return internal

    bearer_supplied = bool(
        request
        and request.headers.get("authorization", "").startswith("Bearer ")
    )
    if request is not None and not bearer_supplied:
        session_user = getattr(request.state, "auth_user", None)
        if not isinstance(session_user, AuthenticatedUser):
            session_token = request.cookies.get(_session_config.cookie_name, "")
            if session_token and _session_config.configured:
                try:
                    session_user = decode_session_token(
                        session_token,
                        _session_config,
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
            )

    policy = _auth_policy()
    if policy in {"development", "test"}:
        return _development_principal(request, requested_person_id)
    if policy == "session":
        raise HTTPException(status_code=401, detail="authentication session is required")
    if policy not in {"oidc", "hybrid"}:
        raise HTTPException(status_code=503, detail="invalid Career DNA auth policy")
    if request is None:
        raise HTTPException(status_code=401, detail="request authentication is required")
    return _oidc_principal(request)


def _privileged_roles() -> frozenset[str]:
    return frozenset(
        role.strip()
        for role in os.environ.get(
            "CAREER_DNA_PRIVILEGED_ROLES",
            "career_dna_admin,recruiter",
        ).split(",")
        if role.strip()
    )


def _asyncpg_dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    return (
        f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'postgres')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ['POSTGRES_DB']}"
    )


def _person_erasure_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def canonical_person_id(person_id: str) -> str:
    """Reject identity aliases before authorization or persistence."""
    if not isinstance(person_id, str):
        raise HTTPException(status_code=422, detail="person_id is required")
    normalized = person_id.strip()
    if not normalized:
        raise HTTPException(status_code=422, detail="person_id is required")
    if normalized != person_id:
        raise HTTPException(
            status_code=422,
            detail="person_id must not contain surrounding whitespace",
        )
    return normalized


async def erased_person_ids(person_ids: Iterable[str]) -> frozenset[str]:
    """Return identities covered by the durable PostgreSQL erasure barrier."""
    normalized = tuple(dict.fromkeys(
        person_id.strip()
        for person_id in person_ids
        if isinstance(person_id, str) and person_id.strip()
    ))
    if not normalized:
        return frozenset()

    hash_to_person = {
        _person_erasure_hash(person_id): person_id
        for person_id in normalized
    }
    connection = None
    try:
        import asyncpg

        connection = await asyncpg.connect(_asyncpg_dsn())
        rows = await connection.fetch(
            """
            SELECT subject_id_hash
            FROM privacy_erasure_tombstones
            WHERE subject_id_hash = ANY($1::text[])
            """,
            list(hash_to_person),
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Career DNA privacy status is unavailable",
        ) from exc
    finally:
        if connection is not None:
            await connection.close()

    return frozenset(
        hash_to_person[str(row["subject_id_hash"])]
        for row in rows
        if str(row["subject_id_hash"]) in hash_to_person
    )


async def ensure_person_not_erased(person_id: str) -> None:
    """Fail closed when a person has a durable erasure tombstone."""
    normalized = canonical_person_id(person_id)
    if normalized in await erased_person_ids((normalized,)):
        raise HTTPException(
            status_code=410,
            detail="This identity was erased and is no longer available",
        )


async def authorize_person(
    request: Request | None,
    person_id: str,
    *,
    allow_privileged: bool = False,
    allow_erased: bool = False,
) -> Principal:
    """Authorize an owner, trusted internal caller, or explicit privileged role."""
    normalized = canonical_person_id(person_id)
    principal = _principal(request, normalized)
    await _require_current_bearer_identity(principal)
    authorized = principal.internal or principal.subject == normalized
    authorized = authorized or (
        allow_privileged
        and bool(principal.roles.intersection(_privileged_roles()))
    )
    if not authorized:
        raise HTTPException(status_code=403, detail="resource belongs to another user")

    # FastAPI always supplies Request for network calls. Direct function calls
    # still rely on their storage-level guards, which keeps unit/service helpers
    # independent from a live privacy database.
    if request is not None and not allow_erased:
        await ensure_person_not_erased(normalized)
    return principal


async def require_authenticated(request: Request | None) -> Principal:
    """Require any trusted caller and apply the bearer lifetime cutoff."""
    principal = _principal(request, "system")
    await _require_current_bearer_identity(principal)
    return principal


async def require_privileged(request: Request | None) -> Principal:
    """Authorize internal services or configured recruiter/admin OIDC roles."""
    principal = _principal(request, "system")
    await _require_current_bearer_identity(principal)
    if (
        principal.internal
        or "development" in principal.roles
        or principal.roles.intersection(_privileged_roles())
    ):
        return principal
    raise HTTPException(status_code=403, detail="privileged role required")


async def require_recruiter(request: Request | None) -> Principal:
    """Require an internal caller or configured recruiter/admin principal."""
    principal = _principal(request, "recruiter")
    await _require_current_bearer_identity(principal)
    if principal.internal or principal.roles.intersection(_privileged_roles()):
        return principal
    raise HTTPException(status_code=403, detail="recruiter role required")


async def require_internal(request: Request | None) -> Principal:
    """Authorize only a trusted service secret, except under explicit local policy."""
    internal = _internal_principal(request)
    if internal is not None:
        return internal
    if _auth_policy() in {"development", "test"}:
        return _development_principal(request, "system")
    raise HTTPException(status_code=401, detail="invalid internal credential")
