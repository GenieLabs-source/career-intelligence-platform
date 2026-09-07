from __future__ import annotations

import hashlib
import json
import os

import redis.asyncio as aioredis

_REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
_TTL_TRAJECTORY = 86400
_TTL_SKILL_GAP = 3600
_TTL_CAREER_DNA = 300
_TTL_PERSON_KEY_INDEX = max(_TTL_SKILL_GAP, _TTL_CAREER_DNA) * 2

# The person-cache write was a Lua script over three keys. Redis requires every
# key an EVAL touches to be in one slot, and a person's barrier, value and index
# keys are not, so on this cluster it never ran. See _set_person_cache.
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


async def _read_person_keys(r, person_id: str, *keys: str) -> list:
    """Read a person's erasure barrier and their cached values.

    One MGET would be fewer round trips and is what this used to do. The cache
    is cluster mode, and a person's barrier key and their value keys hash to
    different slots, so every one of those reads was refused:

        CROSSSLOT Keys in request don't hash to the same slot

    Every caller wrapped that in "except Exception: return None", so it read as
    a cache that simply never had anything in it - the profile was rebuilt from
    the graph on every request and nobody saw an error. Separate reads route
    per key and work.
    """
    erased = await r.get(_person_erasure_key(person_id))
    if erased:
        return [erased] + [None] * len(keys)
    values = []
    for key in keys:
        values.append(await r.get(key))
    return [erased] + values


def _person_token(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()[:16]


def _person_erasure_key(person_id: str) -> str:
    return f"brain:person_erased:{_person_token(person_id)}"


def _person_key_index(person_id: str) -> str:
    return f"brain:person_keys:{_person_token(person_id)}"


def _skill_gap_key(candidate_id: str, target_role: str) -> str:
    legacy_hash = _key("skill_gap", cid=candidate_id, tr=target_role).rsplit(":", 1)[1]
    return f"brain:skill_gap:{_person_token(candidate_id)}:{legacy_hash}"


def _legacy_skill_gap_key(candidate_id: str, target_role: str) -> str:
    return _key("skill_gap", cid=candidate_id, tr=target_role)


async def _set_person_cache(
    person_id: str,
    cache_key: str,
    ttl: int,
    data: dict | list,
) -> bool:
    """Cache one value for a person, unless their record has been erased.

    This was a Lua script over three keys - the erasure barrier, the value and
    the person's key index - which is the right shape for the guarantee and the
    wrong shape for this cache. Redis requires every key an EVAL touches to
    live in one slot, these three do not, and the cache is cluster mode, so
    every write was refused with CROSSSLOT and swallowed by the caller. Nothing
    has been cached for anyone. The delete path a few lines down already knew
    this and works around it one key at a time; the read and write paths never
    got the same treatment.

    The barrier is still honoured, now by checking it either side of the write.
    Erasure sets the barrier and then deletes what it finds, so the only way a
    value survives is a write that read the barrier before it was set and
    landed after the sweep had passed. The check afterwards removes exactly
    that value. It is a compensation rather than a transaction, and it holds
    because the barrier is permanent: once set, it is never unset by anything
    here, so the second read cannot miss it.
    """
    r = _get_redis()
    if await r.get(_person_erasure_key(person_id)):
        return False

    index_key = _person_key_index(person_id)
    await r.setex(cache_key, ttl, json.dumps(data, default=str))
    await r.sadd(index_key, cache_key)
    await r.expire(index_key, _TTL_PERSON_KEY_INDEX)

    if await r.get(_person_erasure_key(person_id)):
        await r.delete(cache_key)
        await r.srem(index_key, cache_key)
        return False
    return True


async def _delete_person_cache_keys(person_id: str) -> int:
    r = _get_redis()
    index_key = _person_key_index(person_id)
    keys = {
        _key("career_dna", pid=person_id),
        index_key,
    }
    keys.update(await r.smembers(index_key))

    async for cache_key in r.scan_iter(
        match=f"brain:skill_gap:{_person_token(person_id)}:*",
        count=100,
    ):
        keys.add(cache_key)

    # Pre-index skill-gap keys hid the candidate ID inside one hash. They cannot
    # be attributed safely, so clear that legacy key shape during migration.
    async for cache_key in r.scan_iter(match="brain:skill_gap:*", count=100):
        key_text = cache_key.decode() if isinstance(cache_key, bytes) else cache_key
        if key_text.count(":") == 2:
            keys.add(cache_key)

    deleted = 0
    # ElastiCache Serverless can distribute these legacy and indexed keys over
    # different cluster slots.  A multi-key DEL then fails with CROSSSLOT and
    # turns an otherwise successful account erasure into a partial failure.
    # Erasure is rare, so use one-key commands and preserve strict error
    # propagation. Keep the index until last so a retry can still discover
    # indexed records after an interruption.
    for cache_key in sorted(keys - {index_key}, key=lambda value: str(value)):
        deleted += await r.delete(cache_key)
    deleted += await r.delete(index_key)
    return deleted


async def get_trajectory(
    current_role: str,
    target_role: str,
    seniority: str,
    max_years: int,
) -> dict | None:
    try:
        r = _get_redis()
        val = await r.get(
            _key(
                "trajectory",
                cr=current_role,
                tr=target_role,
                s=seniority,
                y=max_years,
            )
        )
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_trajectory(
    current_role: str,
    target_role: str,
    seniority: str,
    max_years: int,
    data: dict,
) -> None:
    try:
        r = _get_redis()
        await r.setex(
            _key(
                "trajectory",
                cr=current_role,
                tr=target_role,
                s=seniority,
                y=max_years,
            ),
            _TTL_TRAJECTORY,
            json.dumps(data, default=str),
        )
    except Exception:
        pass


async def get_skill_gap(candidate_id: str, target_role: str) -> list | None:
    try:
        r = _get_redis()
        erased, val, legacy_val = await _read_person_keys(
            r,
            candidate_id,
            _skill_gap_key(candidate_id, target_role),
            _legacy_skill_gap_key(candidate_id, target_role),
        )
        if erased:
            return None
        val = val or legacy_val
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_skill_gap(candidate_id: str, target_role: str, data: list) -> None:
    try:
        await _set_person_cache(
            candidate_id,
            _skill_gap_key(candidate_id, target_role),
            _TTL_SKILL_GAP,
            data,
        )
    except Exception:
        pass


# Short: a plan change should take effect within about a minute, and this sits
# in front of a request that is already slow enough without a second hop.
_TTL_ENTITLEMENTS = 60


async def get_entitlements(person_id: str) -> dict | None:
    try:
        r = _get_redis()
        erased, val = await _read_person_keys(
            r, person_id, _key("entitlements", pid=person_id),
        )
        if erased:
            return None
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_entitlements(person_id: str, data: dict) -> None:
    try:
        await _set_person_cache(
            person_id,
            _key("entitlements", pid=person_id),
            _TTL_ENTITLEMENTS,
            data,
        )
    except Exception:
        pass


async def forget_entitlements(person_id: str) -> None:
    """Drop the cached plan for one person, so a change takes effect at once.

    The TTL alone would clear this within a minute, but a minute spent showing
    a paying customer the locks they just paid to remove is the worst minute
    of the product. brain_api calls this the moment a plan changes.
    """
    try:
        r = _get_redis()
        key = _key("entitlements", pid=person_id)
        await r.delete(key)
        await r.srem(_person_key_index(person_id), key)
    except Exception:
        pass


# A resume ingest runs an extraction, fourteen to eighteen canonicalization
# calls and an embedding pass. That is minutes of work, and it was being done
# inside the upload request - CloudFront gives an origin sixty seconds and then
# returns a 504, so the browser was told the upload failed while the ingest
# carried on and finished. The upload now records a job here and returns; this
# is where the outcome waits to be collected.
_TTL_RESUME_JOB = 3600


def _resume_job_key(person_id: str) -> str:
    return f"brain:resume_job:{_person_token(person_id)}"


async def set_resume_job(person_id: str, data: dict) -> None:
    """Record where an ingest has got to. Never raises: losing the status must
    not lose the ingest."""
    try:
        r = _get_redis()
        await r.setex(
            _resume_job_key(person_id),
            _TTL_RESUME_JOB,
            json.dumps(data, default=str),
        )
    except Exception:
        pass


async def get_resume_job(person_id: str) -> dict | None:
    try:
        r = _get_redis()
        value = await r.get(_resume_job_key(person_id))
        return json.loads(value) if value else None
    except Exception:
        return None


async def get_career_dna(person_id: str) -> dict | None:
    try:
        r = _get_redis()
        erased, val = await _read_person_keys(
            r, person_id, _key("career_dna", pid=person_id),
        )
        if erased:
            return None
        return json.loads(val) if val else None
    except Exception:
        return None


async def set_career_dna(person_id: str, data: dict) -> None:
    try:
        await _set_person_cache(
            person_id,
            _key("career_dna", pid=person_id),
            _TTL_CAREER_DNA,
            data,
        )
    except Exception:
        pass


async def invalidate_person(person_id: str) -> None:
    """Best-effort refresh invalidation used by normal ingestion paths."""
    try:
        await _delete_person_cache_keys(person_id)
    except Exception:
        pass


async def erase_person(person_id: str) -> int:
    """Strictly invalidate all person cache data and permanently block rewrites."""
    r = _get_redis()
    await r.set(_person_erasure_key(person_id), "1")
    return await _delete_person_cache_keys(person_id)
