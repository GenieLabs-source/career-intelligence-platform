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


async def get_profile_intelligence(person_id: str) -> dict | None:
    try:
        r = _get_redis()
        val = await r.get(_key("profile_intelligence", pid=person_id))
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_profile_intelligence(person_id: str, data: dict) -> None:
    """Cache the written half of the profile.

    The prose costs a model call and describes records that change only when a
    resume or an interview does, so re-writing it on every page load would be
    paying repeatedly for the same paragraphs.
    """
    try:
        r = _get_redis()
        await r.setex(
            _key("profile_intelligence", pid=person_id),
            _TTL_CAREER_DNA,
            json.dumps(data, default=str),
        )
    except Exception:
        pass


async def invalidate_person(person_id: str) -> None:
    """Clear all cached data for a person (call after ingest/update)."""
    try:
        r = _get_redis()
        k = _key("career_dna", pid=person_id)
        await r.delete(k)
    except Exception:
        pass
