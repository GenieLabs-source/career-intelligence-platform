from __future__ import annotations

import hashlib
import json
import os
from typing import Any

import redis.asyncio as aioredis

_REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
_TTL_TRAJECTORY = 86400   # 24 hours
_TTL_SKILL_GAP  = 3600    # 1 hour
_TTL_CAREER_DNA = 300     # 5 minutes

_pool: aioredis.Redis | None = None


class PersonCachePrivacyError(RuntimeError):
    """A privacy-bound cache write could not be proved safe or compensated."""


_DELETE_IF_VALUE_LUA = """
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def _get_redis() -> aioredis.Redis:
    global _pool
    if _pool is None:
        _pool = aioredis.from_url(_REDIS_URL, decode_responses=True)
    return _pool


def _key(namespace: str, **params) -> str:
    raw = json.dumps(params, sort_keys=True)
    h = hashlib.sha256(raw.encode()).hexdigest()[:16]
    return f"brain:{namespace}:{h}"


async def get_trajectory(current_role: str, target_role: str, seniority: str, max_years: int) -> dict | None:
    try:
        r = _get_redis()
        k = _key("trajectory", cr=current_role, tr=target_role, s=seniority, y=max_years)
        val = await r.get(k)
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_trajectory(current_role: str, target_role: str, seniority: str, max_years: int, data: dict) -> None:
    try:
        r = _get_redis()
        k = _key("trajectory", cr=current_role, tr=target_role, s=seniority, y=max_years)
        await r.setex(k, _TTL_TRAJECTORY, json.dumps(data, default=str))
    except Exception:
        pass


async def get_skill_gap(candidate_id: str, target_role: str) -> list | None:
    try:
        r = _get_redis()
        k = _key("skill_gap", cid=candidate_id, tr=target_role)
        val = await r.get(k)
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_skill_gap(candidate_id: str, target_role: str, data: list) -> None:
    try:
        r = _get_redis()
        k = _key("skill_gap", cid=candidate_id, tr=target_role)
        await r.setex(k, _TTL_SKILL_GAP, json.dumps(data, default=str))
    except Exception:
        pass


async def get_career_dna(person_id: str) -> dict | None:
    try:
        r = _get_redis()
        k = _key("career_dna", pid=person_id)
        val = await r.get(k)
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_career_dna(person_id: str, data: dict) -> None:
    try:
        r = _get_redis()
        k = _key("career_dna", pid=person_id)
        await r.setex(k, _TTL_CAREER_DNA, json.dumps(data, default=str))
    except Exception:
        pass


async def get_profile_intelligence(
    person_id: str,
    *,
    source_digest: str | None = None,
) -> dict | None:
    try:
        r = _get_redis()
        val = await r.get(_key("profile_intelligence", pid=person_id))
        cached = json.loads(val) if val else None
        if source_digest is None:
            if isinstance(cached, dict) and isinstance(cached.get("result"), dict):
                return cached["result"]
            return cached
        if not isinstance(cached, dict):
            return None
        if cached.get("source_digest") != source_digest:
            return None
        result = cached.get("result")
        return result if isinstance(result, dict) else None
    except Exception:
        return None


async def set_profile_intelligence(
    person_id: str,
    data: dict,
    *,
    source_digest: str | None = None,
    expected_identity_epoch: int | None = None,
) -> None:
    """Cache the written half of the profile.

    The prose costs a model call and describes records that change only when a
    resume or an interview does, so re-writing it on every page load would be
    paying repeatedly for the same paragraphs.
    """
    from ..privacy_erasure import person_identity_guard

    payload: dict[str, Any] = data
    if source_digest is not None:
        payload = {"source_digest": source_digest, "result": data}
    encoded = json.dumps(payload, default=str)
    key = _key("profile_intelligence", pid=person_id)
    if expected_identity_epoch is None:
        try:
            await _get_redis().setex(key, _TTL_CAREER_DNA, encoded)
        except Exception:
            return
        return

    async with person_identity_guard(person_id, expected_identity_epoch):
        r = _get_redis()
        try:
            await r.setex(key, _TTL_CAREER_DNA, encoded)
        except Exception:
            try:
                # Delete only the value written by this operation. A fresh
                # identity cannot replace it while the deletion lock is held,
                # but CAS also avoids disturbing a concurrent same-generation
                # refresh when the failed SET never reached Redis.
                await r.eval(_DELETE_IF_VALUE_LUA, 1, key, encoded)
            except Exception as cleanup_exc:
                raise PersonCachePrivacyError(
                    "profile cache privacy compensation failed"
                ) from cleanup_exc
            raise


def person_cache_keys(person_id: str) -> tuple[str, ...]:
    """Predictable Brain-owned cache records that contain person data."""
    return (
        _key("career_dna", pid=person_id),
        _key("profile_intelligence", pid=person_id),
    )


async def invalidate_person(person_id: str, *, strict: bool = False) -> None:
    """Clear all cached data for a person (call after ingest/update).

    Ordinary cache refreshes remain best effort. Privacy compensation must set
    ``strict=True`` so a failed delete cannot be mistaken for a completed
    removal of the value that raced with account erasure.
    """
    try:
        r = _get_redis()
        # Keep these as individual commands: ElastiCache Serverless may place
        # the hashed keys in different cluster slots.
        for key in person_cache_keys(person_id):
            await r.delete(key)
    except Exception:
        if strict:
            raise
