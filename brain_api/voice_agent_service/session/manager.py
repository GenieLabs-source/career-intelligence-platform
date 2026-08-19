from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass

from ..config import config


@dataclass
class SessionClaims:
    session_id: str
    user_id: str          # person_id — scopes the call to the right Career DNA
    issued_at: float
    expires_at: float


class SessionError(Exception):
    pass


def _sign(payload_b64: str) -> str:
    sig = hmac.new(
        config.SESSION_SIGNING_SECRET.encode(),
        payload_b64.encode(),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint_session_token(user_id: str) -> tuple[str, SessionClaims]:
    """
    Called after the SaaS has already authenticated the user. We issue a short-lived,
    signed voice-session token that maps back to person_id. This is the auth handoff:
    the SaaS vouches for the user; we scope voice + Career DNA to them.
    """
    now = time.time()
    claims = SessionClaims(
        session_id=str(uuid.uuid4()),
        user_id=user_id,
        issued_at=now,
        expires_at=now + config.SESSION_TTL_SECONDS,
    )
    payload = _b64(json.dumps(claims.__dict__).encode())
    token = f"{payload}.{_sign(payload)}"
    return token, claims


def verify_session_token(token: str) -> SessionClaims:
    try:
        payload, sig = token.split(".", 1)
    except ValueError as exc:
        raise SessionError("malformed token") from exc
    if not hmac.compare_digest(sig, _sign(payload)):
        raise SessionError("bad signature")
    data = json.loads(_unb64(payload))
    claims = SessionClaims(**data)
    if time.time() > claims.expires_at:
        raise SessionError("token expired")
    return claims
