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


class PersonCachePrivacyError(RuntimeError):
    """A compensating cache deletion could not be proven complete."""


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
    *,
    identity_epoch: int | None = None,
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

    The barrier is still checked on both sides of the write. Reactivation now
    removes that marker, so callers preparing personal data also pass the
    retained identity epoch captured before their source read. The Postgres
    guard then prevents delete/reactivate ABA while this Redis write commits.
    """
    async def compensate(r, index_key: str) -> None:
        try:
            await r.delete(cache_key)
            await r.srem(index_key, cache_key)
        except Exception as exc:
            raise PersonCachePrivacyError(
                "person cache privacy compensation failed"
            ) from exc

    async def write() -> bool:
        r = _get_redis()
        if await r.get(_person_erasure_key(person_id)):
            return False

        index_key = _person_key_index(person_id)
        try:
            await r.setex(cache_key, ttl, json.dumps(data, default=str))
            await r.sadd(index_key, cache_key)
            await r.expire(index_key, _TTL_PERSON_KEY_INDEX)
        except Exception:
            # A value without its ownership index could survive reactivation.
            # Remove it before allowing ordinary cache failure handling to
            # continue; failure of this compensating delete is privacy-critical.
            await compensate(r, index_key)
            raise

        try:
            erased_after_write = await r.get(_person_erasure_key(person_id))
        except Exception as exc:
            # Once the value exists, an unavailable privacy check is not a
            # cache miss: its state is indeterminate. Remove the value and
            # surface the failed proof instead of swallowing it as ordinary
            # cache unavailability.
            await compensate(r, index_key)
            raise PersonCachePrivacyError(
                "person cache post-write privacy check failed"
            ) from exc
        if erased_after_write:
            # This is privacy compensation, so failures deliberately propagate.
            await compensate(r, index_key)
            return False
        return True

    if identity_epoch is None:
        return await write()

    from memory import semantic as semantic_memory

    async with semantic_memory.person_ingestion_guard(
        person_id,
        expected_identity_epoch=identity_epoch,
    ):
        return await write()


async def _delete_person_cache_keys(person_id: str) -> int:
    r = _get_redis()
    index_key = _person_key_index(person_id)
    keys = {
        _key("career_dna", pid=person_id),
        _key("entitlements", pid=person_id),
        _resume_job_key(person_id),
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


async def set_skill_gap(
    candidate_id: str,
    target_role: str,
    data: list,
    *,
    identity_epoch: int | None = None,
) -> None:
    try:
        await _set_person_cache(
            candidate_id,
            _skill_gap_key(candidate_id, target_role),
            _TTL_SKILL_GAP,
            data,
            identity_epoch=identity_epoch,
        )
    except Exception as exc:
        from memory.semantic import PersonErasedError

        if isinstance(exc, (PersonErasedError, PersonCachePrivacyError)):
            raise
        return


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


async def set_entitlements(
    person_id: str,
    data: dict,
    *,
    identity_epoch: int | None = None,
) -> None:
    try:
        await _set_person_cache(
            person_id,
            _key("entitlements", pid=person_id),
            _TTL_ENTITLEMENTS,
            data,
            identity_epoch=identity_epoch,
        )
    except Exception as exc:
        from memory.semantic import PersonErasedError

        if isinstance(exc, (PersonErasedError, PersonCachePrivacyError)):
            raise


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

_SET_RESUME_JOB_IF_CURRENT_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current then
  local decoded_ok, decoded = pcall(cjson.decode, current)
  if decoded_ok and type(decoded) == 'table' then
    local current_order = tonumber(decoded['upload_order'])
    local incoming_order = tonumber(ARGV[3])
    local current_epoch = tonumber(decoded['identity_epoch']) or 0
    local incoming_epoch = tonumber(ARGV[5])
    if current_epoch > incoming_epoch then
      return 0
    end
    if current_epoch < incoming_epoch then
      current_order = nil
    end
    if current_order and current_order > incoming_order then
      return 0
    end
    if current_order and current_order == incoming_order then
      local current_status = tostring(decoded['status'] or '')
      local incoming_status = tostring(ARGV[4] or '')
      local function rank(status)
        if status == 'processing' then return 0 end
        if status == 'error' or status == 'superseded' then return 1 end
        return 2
      end
      if rank(current_status) > rank(incoming_status) then
        return 0
      end
    end
  end
end
redis.call('SETEX', KEYS[1], ARGV[1], ARGV[2])
return 1
"""


def _resume_job_status_rank(status: str) -> int:
    if status == "processing":
        return 0
    if status in {"error", "superseded"}:
        return 1
    return 2


def _resume_job_key(person_id: str) -> str:
    return f"brain:resume_job:{_person_token(person_id)}"


async def _set_resume_job_if_current(r, key: str, data: dict) -> bool:
    """Atomically keep the newest upload's state in the one Redis key."""
    upload_order = data.get("upload_order")
    if type(upload_order) is not int or upload_order < 1:
        return False
    payload = json.dumps(data, default=str)
    if hasattr(r, "eval"):
        written = await r.eval(
            _SET_RESUME_JOB_IF_CURRENT_SCRIPT,
            1,
            key,
            _TTL_RESUME_JOB,
            payload,
            upload_order,
            str(data.get("status") or ""),
            data["identity_epoch"],
        )
        return written == 1

    # Lightweight Redis doubles used in unit tests need not implement Lua.
    # Production redis-py always takes the atomic path above.
    existing_raw = await r.get(key)
    if existing_raw:
        try:
            existing = json.loads(existing_raw)
        except (TypeError, json.JSONDecodeError):
            existing = {}
        existing_order = existing.get("upload_order")
        existing_epoch = existing.get("identity_epoch")
        incoming_epoch = data["identity_epoch"]
        if type(existing_epoch) is not int:
            existing_epoch = 0
        if existing_epoch > incoming_epoch:
            return False
        same_epoch = existing_epoch == incoming_epoch
        if same_epoch and type(existing_order) is int and existing_order > upload_order:
            return False
        if same_epoch and type(existing_order) is int and existing_order == upload_order:
            if _resume_job_status_rank(
                str(existing.get("status") or "")
            ) > _resume_job_status_rank(str(data.get("status") or "")):
                return False
    await r.setex(key, _TTL_RESUME_JOB, payload)
    return True


async def set_resume_job(person_id: str, data: dict) -> bool:
    """Record only the current upload's state while honoring erasure.

    The marker checks bracket the atomic, upload-ordered write.  If erasure
    lands between them, compensating deletion is strict: failure propagates so
    privacy cleanup is never reported as complete on an assumption.
    """
    identity_epoch = data.get("identity_epoch")
    if type(identity_epoch) is not int or identity_epoch < 0:
        return False

    from memory import semantic as semantic_memory

    async with semantic_memory.person_ingestion_guard(
        person_id,
        expected_identity_epoch=identity_epoch,
    ):
        r = _get_redis()
        marker_key = _person_erasure_key(person_id)
        if await r.get(marker_key):
            return False
        job_key = _resume_job_key(person_id)
        written = await _set_resume_job_if_current(r, job_key, data)
        if not written:
            return False
        if await r.get(marker_key):
            await r.delete(job_key)
            return False
        return True


async def get_resume_job(person_id: str) -> dict | None:
    try:
        r = _get_redis()
        erased, value = await _read_person_keys(
            r,
            person_id,
            _resume_job_key(person_id),
        )
        if erased:
            return None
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


async def set_career_dna(
    person_id: str,
    data: dict,
    *,
    identity_epoch: int | None = None,
) -> None:
    try:
        await _set_person_cache(
            person_id,
            _key("career_dna", pid=person_id),
            _TTL_CAREER_DNA,
            data,
            identity_epoch=identity_epoch,
        )
    except Exception as exc:
        from memory.semantic import PersonErasedError

        if isinstance(exc, (PersonErasedError, PersonCachePrivacyError)):
            raise


async def invalidate_person(
    person_id: str,
    *,
    strict: bool = False,
    expected_identity_epoch: int | None = None,
) -> None:
    """Best-effort refresh invalidation used by normal ingestion paths."""
    try:
        if expected_identity_epoch is None:
            await _delete_person_cache_keys(person_id)
        else:
            from memory import semantic as semantic_memory

            async with semantic_memory.person_ingestion_guard(
                person_id,
                expected_identity_epoch=expected_identity_epoch,
            ):
                await _delete_person_cache_keys(person_id)
    except Exception as exc:
        from memory.semantic import PersonErasedError

        if strict or isinstance(exc, PersonErasedError):
            raise


async def erase_person(person_id: str) -> int:
    """Strictly invalidate all person cache data and block rewrites."""
    r = _get_redis()
    await r.set(_person_erasure_key(person_id), "1")
    return await _delete_person_cache_keys(person_id)


async def reactivate_person(person_id: str) -> int:
    """Start a deliberately reactivated identity with an empty cache.

    Keep the erasure marker in place while stale values are removed.  If Redis
    fails midway, the marker survives and the account remains fail-closed; a
    retry can safely repeat the sweep.  Removing the marker is deliberately the
    final operation.
    """
    r = _get_redis()
    deleted = await _delete_person_cache_keys(person_id)
    deleted += await r.delete(_person_erasure_key(person_id))
    return deleted
