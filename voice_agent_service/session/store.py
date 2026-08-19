from __future__ import annotations

import secrets
import time

from ..config import config

# Opaque session-token → person_id store. Redis-backed (shared across workers /
# instances); falls back to in-process memory only for single-worker dev.
#
# Security: the token is random and opaque — it carries NO identity. The mapping to
# the real person_id lives only here, server-side, and expires. Even if the token
# leaks (browser, ElevenLabs logs), it is short-lived, single-session, and reveals
# nothing about the user.

_PREFIX = "voice_session:"
_mem: dict[str, tuple[str, float]] = {}

try:  # optional — present in the stack
    import redis.asyncio as _aioredis
except Exception:  # pragma: no cover
    _aioredis = None


def _redis():
    if _aioredis and config.REDIS_URL:
        return _aioredis.from_url(config.REDIS_URL, decode_responses=True)
    return None


async def mint(person_id: str) -> str:
    """Create an opaque token bound to person_id, with TTL. Returns the token."""
    token = secrets.token_urlsafe(24)
    ttl = config.SESSION_TTL_SECONDS
    r = _redis()
    if r is not None:
        try:
            await r.set(_PREFIX + token, person_id, ex=ttl)
            return token
        finally:
            await r.aclose()
    _mem[token] = (person_id, time.time() + ttl)
    return token


async def resolve(token: str) -> str | None:
    """Return the person_id for a valid, unexpired token, else None."""
    if not token:
        return None
    r = _redis()
    if r is not None:
        try:
            return await r.get(_PREFIX + token)
        finally:
            await r.aclose()
    entry = _mem.get(token)
    if not entry:
        return None
    person_id, exp = entry
    if time.time() > exp:
        _mem.pop(token, None)
        return None
    return person_id


async def revoke(token: str) -> None:
    r = _redis()
    if r is not None:
        try:
            await r.delete(_PREFIX + token)
        finally:
            await r.aclose()
    else:
        _mem.pop(token, None)
