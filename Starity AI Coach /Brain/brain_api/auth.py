from __future__ import annotations

import os

from fastapi import Request, HTTPException

# Clerk (or any OIDC) config. When set, incoming requests must carry a valid
# Bearer JWT; we verify it and derive person_id from `sub`. When unset (dev),
# we fall back to a trusted `X-Person-Id` header (assumes your own proxy/auth).
CLERK_ISSUER = os.environ.get("CLERK_ISSUER", "").rstrip("/")
CLERK_JWKS_URL = os.environ.get("CLERK_JWKS_URL", "") or (
    f"{CLERK_ISSUER}/.well-known/jwks.json" if CLERK_ISSUER else ""
)
AUTH_ENABLED = bool(CLERK_JWKS_URL)

_jwk_client = None


def _client():
    global _jwk_client
    if _jwk_client is None:
        import jwt
        _jwk_client = jwt.PyJWKClient(CLERK_JWKS_URL)
    return _jwk_client


async def current_person(request: Request) -> str | None:
    """
    FastAPI dependency → returns the authenticated person_id.
    Prod: verifies the Clerk JWT. Dev: trusts X-Person-Id (behind your own auth).
    """
    if not AUTH_ENABLED:
        return request.headers.get("x-person-id")

    import jwt
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = header[7:]
    try:
        signing_key = _client().get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, signing_key.key, algorithms=["RS256"],
            issuer=CLERK_ISSUER or None, options={"verify_aud": False},
        )
        return claims.get("sub")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=401, detail=f"invalid token: {exc}")
