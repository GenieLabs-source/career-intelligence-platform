from __future__ import annotations

import hmac
import hashlib
import os
from dataclasses import dataclass
from typing import Any, Iterable

from fastapi import HTTPException, Request

_jwk_clients: dict[str, Any] = {}


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str]
    internal: bool = False


def _environment() -> str:
    return os.environ.get(
        "CAREER_DNA_ENV",
        os.environ.get("BRAIN_ENV", "development"),
    ).strip().lower()


def _auth_policy() -> str:
    configured = os.environ.get("CAREER_DNA_AUTH_POLICY", "").strip().lower()
    if configured:
        return configured
    return "oidc" if _environment() in {"staging", "production"} else "development"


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

    if policy == "oidc":
        ready = not missing
        detail = "configured" if ready else "oidc_configuration_incomplete"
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
            "configured": not missing,
            "required_env": oidc_env,
            "missing_env": missing,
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

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise HTTPException(status_code=401, detail="token has no subject")
    return Principal(subject=subject.strip(), roles=_claim_roles(claims))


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

    policy = _auth_policy()
    if policy in {"development", "test"}:
        return _development_principal(request, requested_person_id)
    if policy != "oidc":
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


async def require_privileged(request: Request | None) -> Principal:
    """Authorize internal services or configured recruiter/admin OIDC roles."""
    principal = _principal(request, "system")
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
