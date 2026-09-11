from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from dataclasses import asdict, dataclass

from ..config import config

# Opaque session-token → person_id store. Redis-backed (shared across workers /
# instances); falls back to in-process memory only for single-worker dev.
#
# Security: the token is random and opaque — it carries NO identity. The mapping to
# the real person_id lives only here, server-side, and expires. Even if the token
# leaks (browser, ElevenLabs logs), it is short-lived, single-session, and reveals
# nothing about the user.

_PREFIX = "voice_session:"
_FINALIZATION_PREFIX = "voice_finalization:"


class PersonErasedError(RuntimeError):
    pass


class SessionStoreUnavailableError(RuntimeError):
    pass


def _erasure_key(person_id: str) -> str:
    subject_hash = hashlib.sha256(person_id.encode()).hexdigest()
    return f"privacy_erased:{subject_hash}"


@dataclass(frozen=True)
class SessionRecord:
    person_id: str
    session_id: str
    issued_at: float


@dataclass(frozen=True)
class PendingFinalization:
    person_id: str
    session_id: str
    minutes: float
    queued_at: float


_mem: dict[str, tuple[SessionRecord, float]] = {}
_pending_mem: dict[str, tuple[PendingFinalization, float]] = {}

try:  # optional — present in the stack
    import redis.asyncio as _aioredis
except Exception:  # pragma: no cover
    _aioredis = None


def _redis():
    if _aioredis and config.REDIS_URL:
        return _aioredis.from_url(config.REDIS_URL, decode_responses=True)
    return None


async def mint(person_id: str, *, session_id: str | None = None) -> str:
    """Create an opaque token bound to person_id, with TTL. Returns the token."""
    token = secrets.token_urlsafe(24)
    ttl = config.SESSION_TTL_SECONDS
    record = SessionRecord(
        person_id=person_id,
        session_id=session_id or str(uuid.uuid4()),
        issued_at=time.time(),
    )
    r = _redis()
    if r is not None:
        # One EVAL over both keys is not available here. The erasure barrier is
        # keyed by person and the token by itself, so in cluster mode - which is
        # what ElastiCache Serverless runs - they land in different hash slots
        # and the whole script is refused with CROSSSLOT. The barrier is instead
        # re-read after the write and the token withdrawn if an erasure arrived
        # in between: the same guarantee that no token outlives an erasure, from
        # commands that each touch one key.
        erasure_key = _erasure_key(person_id)
        token_key = _PREFIX + token
        try:
            if await r.exists(erasure_key):
                raise PersonErasedError("account has been erased")
            await r.set(token_key, json.dumps(asdict(record)), ex=ttl)
            if await r.exists(erasure_key):
                await r.delete(token_key)
                raise PersonErasedError("account has been erased")
            return token
        finally:
            await r.aclose()
    if config.ENVIRONMENT in {"staging", "production"}:
        raise SessionStoreUnavailableError("Redis session storage is required")
    _mem[token] = (record, time.time() + ttl)
    return token


def _decode_record(value: str | None) -> SessionRecord | None:
    if not value:
        return None
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not payload.get("person_id"):
        return None
    record = SessionRecord(
        person_id=str(payload["person_id"]),
        session_id=str(payload.get("session_id") or ""),
        issued_at=float(payload.get("issued_at") or 0.0),
    )
    if not record.session_id or record.issued_at <= 0:
        return None
    return record


async def resolve_record(token: str) -> SessionRecord | None:
    """Return the session record for a valid, unexpired token."""
    if not token:
        return None
    r = _redis()
    if r is not None:
        try:
            return _decode_record(await r.get(_PREFIX + token))
        finally:
            await r.aclose()
    entry = _mem.get(token)
    if not entry:
        return None
    record, exp = entry
    if time.time() > exp:
        _mem.pop(token, None)
        return None
    return record


async def resolve(token: str) -> str | None:
    record = await resolve_record(token)
    return record.person_id if record else None


async def revoke(token: str) -> None:
    r = _redis()
    if r is not None:
        try:
            await r.delete(_PREFIX + token)
        finally:
            await r.aclose()
    else:
        _mem.pop(token, None)


def _decode_finalization(value: str | None) -> PendingFinalization | None:
    if not value:
        return None
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        record = PendingFinalization(
            person_id=str(payload["person_id"]),
            session_id=str(payload["session_id"]),
            minutes=float(payload["minutes"]),
            queued_at=float(payload["queued_at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    if (
        not record.person_id
        or not record.session_id
        or record.minutes <= 0
        or record.queued_at <= 0
    ):
        return None
    return record


async def handoff_finalization(
    token: str,
    record: SessionRecord,
    *,
    minutes: float,
) -> PendingFinalization:
    """Persist usage for retry and revoke the browser token atomically."""
    ttl = max(60, config.VOICE_FINALIZATION_TTL_SECONDS)
    pending = PendingFinalization(
        person_id=record.person_id,
        session_id=record.session_id,
        minutes=max(float(minutes), 1.0 / 60.0),
        queued_at=time.time(),
    )
    key = _FINALIZATION_PREFIX + record.session_id
    payload = json.dumps(asdict(pending))
    r = _redis()
    if r is not None:
        # Three keys, three hash slots: the same CROSSSLOT refusal as mint().
        # Single-use is still enforced by SET NX on the finalization key, not by
        # the token delete, so a replay of a token that outlived a crash finds
        # the record already there and returns it rather than queueing twice.
        erasure_key = _erasure_key(record.person_id)
        token_key = _PREFIX + token
        try:
            if await r.exists(erasure_key):
                await r.delete(token_key)
                raise PersonErasedError("account has been erased")
            created = await r.set(key, payload, ex=ttl, nx=True)
            await r.delete(token_key)
            if await r.exists(erasure_key):
                await r.delete(key)
                raise PersonErasedError("account has been erased")
            stored = pending if created else _decode_finalization(await r.get(key))
            if stored is None:
                raise RuntimeError("voice finalization record is invalid")
            if (
                stored.person_id != record.person_id
                or stored.session_id != record.session_id
            ):
                raise RuntimeError("voice finalization identity mismatch")
            return stored
        finally:
            await r.aclose()

    if config.ENVIRONMENT in {"staging", "production"}:
        raise SessionStoreUnavailableError("Redis finalization storage is required")
    existing = _pending_mem.get(record.session_id)
    if existing and existing[1] > time.time():
        pending = existing[0]
    else:
        _pending_mem[record.session_id] = (pending, time.time() + ttl)
    _mem.pop(token, None)
    return pending


async def pending_finalizations(*, limit: int = 50) -> list[PendingFinalization]:
    if limit <= 0:
        return []
    r = _redis()
    if r is not None:
        records = []
        try:
            async for key in r.scan_iter(
                match=f"{_FINALIZATION_PREFIX}*",
                count=max(limit, 10),
            ):
                record = _decode_finalization(await r.get(key))
                if record is not None:
                    records.append(record)
                if len(records) >= limit:
                    break
            return sorted(records, key=lambda item: item.queued_at)
        finally:
            await r.aclose()

    now = time.time()
    for session_id, (_record, expires_at) in list(_pending_mem.items()):
        if expires_at <= now:
            _pending_mem.pop(session_id, None)
    records = [item[0] for item in _pending_mem.values()]
    return sorted(records, key=lambda item: item.queued_at)[:limit]


async def complete_finalization(session_id: str) -> None:
    r = _redis()
    if r is not None:
        try:
            await r.delete(_FINALIZATION_PREFIX + session_id)
        finally:
            await r.aclose()
    else:
        _pending_mem.pop(session_id, None)


async def backend_ready() -> bool:
    r = _redis()
    if r is None:
        return config.ENVIRONMENT not in {"staging", "production"}
    try:
        return bool(await r.ping())
    except Exception:
        return False
    finally:
        await r.aclose()
