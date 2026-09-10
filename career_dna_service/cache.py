from __future__ import annotations

import hashlib
import json
import os
import secrets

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


async def _delete_person_cache_keys(
    person_id: str,
    *,
    include_resume_job: bool = True,
) -> int:
    """Delete cached person data, optionally including upload job state.

    Profile refreshes must leave the accepted resume upload's status available
    for the browser to poll. Privacy lifecycle operations use the safer default
    and remove that status together with every other person-scoped cache key.
    """
    r = _get_redis()
    index_key = _person_key_index(person_id)
    resume_job_key = _resume_job_key(person_id)
    keys = {
        _key("career_dna", pid=person_id),
        _key("entitlements", pid=person_id),
        index_key,
    }
    if include_resume_job:
        keys.add(resume_job_key)
    keys.update(await r.smembers(index_key))

    # Resume jobs are not normally part of the generic person-key index, but
    # preserve the invariant even if a stale deployment indexed one.
    if not include_resume_job:
        keys.discard(resume_job_key)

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

# A live worker renews every 30 seconds. Two minutes gives it several missed
# heartbeats during a transient outage while still leaving ample time inside
# onboarding's polling window for a replacement process to recover the job.
# Only explicit user retries or the durable recovery sweep may reclaim an
# expired claim; passive request replays continue to attach.
_RESUME_PROCESSING_LEASE_SECONDS = 2 * 60

_SET_RESUME_JOB_IF_CURRENT_SCRIPT = """
local current = redis.call('GET', KEYS[1])
local write_payload = ARGV[2]
local incoming_ok, incoming = pcall(cjson.decode, ARGV[2])
if not incoming_ok or type(incoming) ~= 'table' then
  return redis.error_reply('incoming resume job state is invalid')
end
local incoming_claim_value = incoming['claim_id']
local incoming_has_claim_id = incoming_claim_value ~= nil
if incoming_has_claim_id and
   (type(incoming_claim_value) ~= 'string' or incoming_claim_value == '') then
  return 0
end
local incoming_claim_id = tostring(incoming_claim_value or '')

if not current then
  -- A claimed execution may only update the exact live claim. If eviction or
  -- TTL expiry removed it, allowing the worker to recreate the key would open
  -- an ABA hole after a later claim reused the same epoch/order/attempt.
  if incoming_has_claim_id then
    return 0
  end
  redis.call('SETEX', KEYS[1], ARGV[1], ARGV[2])
  return 1
end

local decoded_ok, decoded = pcall(cjson.decode, current)
if decoded_ok and type(decoded) == 'table' then
  local current_claim_value = decoded['claim_id']
  local current_has_claim_id = current_claim_value ~= nil
  if current_has_claim_id and
     (type(current_claim_value) ~= 'string' or current_claim_value == '') then
    return 0
  end
  local current_claim_id = tostring(current_claim_value or '')
  if incoming_has_claim_id or current_has_claim_id then
    if not incoming_has_claim_id or not current_has_claim_id or
       incoming_claim_id ~= current_claim_id then
      return 0
    end
  end
  if incoming_has_claim_id then
    -- The cache-issued ordering token is immutable for the life of a claim.
    -- Keep its string representation so cjson's 14-digit numeric precision
    -- cannot collapse distinct microsecond timestamps.
    incoming['claim_started_at_us'] = decoded['claim_started_at_us']
    write_payload = cjson.encode(incoming)
  end

  local current_order = tonumber(decoded['upload_order'])
  local incoming_order = tonumber(ARGV[3])
  local current_epoch = tonumber(decoded['identity_epoch']) or 0
  local incoming_epoch = tonumber(ARGV[5])
  if incoming_has_claim_id then
    -- Claimed work is an exact compare-and-set, including its identity and
    -- canonical order. Only unclaimed legacy writers retain newest-wins rules.
    if current_epoch ~= incoming_epoch or not current_order or
       current_order ~= incoming_order then
      return 0
    end
  else
    if current_epoch > incoming_epoch then
      return 0
    end
    if current_epoch < incoming_epoch then
      current_order = nil
    end
    if current_order and current_order > incoming_order then
      return 0
    end
  end
  if current_order and current_order == incoming_order then
    -- A claimed attempt is one logical execution of one parsed document.
    -- Its terminal write must not be allowed to finish a later retry or a
    -- different document that was accidentally sent with the same order.
    local current_fingerprint = tostring(decoded['resume_fingerprint'] or '')
    local incoming_fingerprint = tostring(incoming['resume_fingerprint'] or '')
    if incoming_has_claim_id and
       (current_fingerprint == '' or current_fingerprint ~= incoming_fingerprint) then
      return 0
    end
    if not incoming_has_claim_id and current_fingerprint ~= '' and
       current_fingerprint ~= incoming_fingerprint then
      return 0
    end
    local current_attempt = tonumber(decoded['attempt'])
    local incoming_attempt = tonumber(incoming['attempt'])
    if incoming_has_claim_id and
       (not current_attempt or current_attempt ~= incoming_attempt) then
      return 0
    end
    if not incoming_has_claim_id and current_attempt and
       current_attempt ~= incoming_attempt then
      return 0
    end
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
elseif incoming_has_claim_id then
  -- Claimed work never repairs or replaces state it cannot authenticate.
  return 0
end

-- The no-claim path exists only for jobs written by an older deployment.
-- Once either side has a claim id, the equality fence above is mandatory.
redis.call('SETEX', KEYS[1], ARGV[1], write_payload)
return 1
"""


_CLAIM_RESUME_JOB_SCRIPT = """
local current_raw = redis.call('GET', KEYS[1])
local incoming_ok, incoming = pcall(cjson.decode, ARGV[2])
if not incoming_ok or type(incoming) ~= 'table' then
  return redis.error_reply('incoming resume job state is invalid')
end
if type(incoming['claim_id']) ~= 'string' or incoming['claim_id'] == '' then
  return redis.error_reply('incoming resume job claim id is invalid')
end
local redis_time = redis.call('TIME')
local now_seconds = tonumber(redis_time[1])
local now_microseconds = tonumber(redis_time[2])
local now_us = now_seconds * 1000000 + now_microseconds
local lease_seconds = tonumber(ARGV[4])
local prior_claim_started_at_us = nil

local function save(job)
  redis.call('SETEX', KEYS[1], ARGV[1], cjson.encode(job))
end

local function answer(action, job, reason)
  return cjson.encode({action=action, job=job, reason=reason})
end

local function start(attempt, reason)
  local claim_started_at_us = now_us
  if prior_claim_started_at_us and
     claim_started_at_us <= prior_claim_started_at_us then
    claim_started_at_us = prior_claim_started_at_us + 1
  end
  incoming['status'] = 'processing'
  incoming['attempt'] = attempt
  -- Redis's embedded cjson encodes only 14 significant digits. Current epoch
  -- microseconds need 16, so store the exact decimal string and normalize it
  -- back to an integer in Python.
  incoming['claim_started_at_us'] = string.format('%.0f', claim_started_at_us)
  incoming['processing_lease_expires_at'] = now_seconds + lease_seconds
  save(incoming)
  return answer('start', incoming, reason)
end

if not current_raw then
  return start(1, 'new')
end

local current_ok, current = pcall(cjson.decode, current_raw)
if not current_ok or type(current) ~= 'table' then
  return redis.error_reply('stored resume job state is invalid')
end
prior_claim_started_at_us = tonumber(current['claim_started_at_us'])

local current_epoch = tonumber(current['identity_epoch']) or 0
local incoming_epoch = tonumber(incoming['identity_epoch'])
if current_epoch > incoming_epoch then
  return answer('rejected', current, 'stale_identity')
end
if current_epoch < incoming_epoch then
  return start(1, 'new_identity')
end

local current_order = tonumber(current['upload_order'])
local incoming_order = tonumber(incoming['upload_order'])
if not current_order then
  return redis.error_reply('stored resume job order is invalid')
end
if current_order > incoming_order then
  return answer('rejected', current, 'older_upload')
end

local current_fingerprint = tostring(current['resume_fingerprint'] or '')
local incoming_fingerprint = tostring(incoming['resume_fingerprint'] or '')
if current_order == incoming_order and current_fingerprint == '' then
  -- The existing job predates document binding, so neither attaching nor
  -- restarting can prove that this is the same resume. A new reservation is
  -- the only unambiguous recovery path.
  return answer('rejected', current, 'legacy_job_requires_new_reservation')
end
if current_order == incoming_order and
   current_fingerprint ~= incoming_fingerprint then
  return answer('rejected', current, 'resume_fingerprint_conflict')
end
local coalesced_newer_order = current_order < incoming_order and
  current_fingerprint ~= '' and current_fingerprint == incoming_fingerprint
if current_order < incoming_order and not coalesced_newer_order then
  return start(1, 'newer_upload')
end
if coalesced_newer_order then
  -- Upload order is a reservation ordinal, not a document version. Identical
  -- content keeps the first order as its canonical logical job.
  incoming['upload_order'] = current_order
end

local status = tostring(current['status'] or '')
local explicit_retry = ARGV[3] == '1'
local recover_stale = ARGV[5] == '1'
local retryable_error = status == 'error' and current['retryable'] == true
if explicit_retry and (retryable_error or status == 'partial') then
  return start((tonumber(current['attempt']) or 1) + 1, 'retry')
end
local lease_expires_at = tonumber(current['processing_lease_expires_at'])
if (explicit_retry or recover_stale) and status == 'processing' and lease_expires_at and
   lease_expires_at <= now_seconds then
  return start((tonumber(current['attempt']) or 1) + 1, 'stale_processing_retry')
end
if coalesced_newer_order then
  return answer('existing', current, 'same_resume_coalesced')
end
return answer('existing', current, 'already_admitted')
"""


_RENEW_RESUME_JOB_LEASE_SCRIPT = """
local current_raw = redis.call('GET', KEYS[1])
if not current_raw then
  return 0
end

local current_ok, current = pcall(cjson.decode, current_raw)
if not current_ok or type(current) ~= 'table' then
  return redis.error_reply('stored resume job state is invalid')
end

if tostring(current['status'] or '') ~= 'processing' or
   tonumber(current['identity_epoch']) ~= tonumber(ARGV[3]) or
   tonumber(current['upload_order']) ~= tonumber(ARGV[4]) or
   tostring(current['resume_fingerprint'] or '') ~= ARGV[5] or
   tonumber(current['attempt']) ~= tonumber(ARGV[6]) or
   tostring(current['claim_id'] or '') ~= ARGV[7] then
  return 0
end

local redis_time = redis.call('TIME')
local now_seconds = tonumber(redis_time[1])
current['processing_lease_expires_at'] = now_seconds + tonumber(ARGV[2])
redis.call('SETEX', KEYS[1], ARGV[1], cjson.encode(current))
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


def _resume_claim_started_at_us(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _resume_job_claim_transition(
    current: dict | None,
    incoming: dict,
    *,
    retry: bool,
    recover_stale: bool,
    now_us: int,
) -> dict:
    """Mirror the one-key Lua admission transition for lightweight test stores."""

    def start(attempt: int, reason: str) -> dict:
        claim_started_at_us = now_us
        if current is not None:
            prior_claim_started_at_us = _resume_claim_started_at_us(
                current.get("claim_started_at_us")
            )
            if (
                prior_claim_started_at_us is not None
                and claim_started_at_us <= prior_claim_started_at_us
            ):
                claim_started_at_us = prior_claim_started_at_us + 1
        job = {
            **incoming,
            "status": "processing",
            "attempt": attempt,
            "claim_started_at_us": claim_started_at_us,
            "processing_lease_expires_at": (
                now_us // 1_000_000 + _RESUME_PROCESSING_LEASE_SECONDS
            ),
        }
        return {"action": "start", "job": job, "reason": reason}

    if current is None:
        return start(1, "new")

    current_epoch = current.get("identity_epoch")
    if type(current_epoch) is not int:
        current_epoch = 0
    incoming_epoch = incoming["identity_epoch"]
    if current_epoch > incoming_epoch:
        return {"action": "rejected", "job": current, "reason": "stale_identity"}
    if current_epoch < incoming_epoch:
        return start(1, "new_identity")

    current_order = current.get("upload_order")
    if type(current_order) is not int:
        raise ValueError("stored resume job order is invalid")
    incoming_order = incoming["upload_order"]
    if current_order > incoming_order:
        return {"action": "rejected", "job": current, "reason": "older_upload"}

    current_fingerprint = str(current.get("resume_fingerprint") or "")
    incoming_fingerprint = incoming["resume_fingerprint"]
    if current_order == incoming_order and not current_fingerprint:
        return {
            "action": "rejected",
            "job": current,
            "reason": "legacy_job_requires_new_reservation",
        }
    if (
        current_order == incoming_order
        and current_fingerprint != incoming_fingerprint
    ):
        return {
            "action": "rejected",
            "job": current,
            "reason": "resume_fingerprint_conflict",
        }
    coalesced_newer_order = (
        current_order < incoming_order
        and bool(current_fingerprint)
        and current_fingerprint == incoming_fingerprint
    )
    if current_order < incoming_order and not coalesced_newer_order:
        return start(1, "newer_upload")
    if coalesced_newer_order:
        incoming = {**incoming, "upload_order": current_order}

    status = str(current.get("status") or "")
    retryable_error = status == "error" and current.get("retryable") is True
    if retry and (retryable_error or status == "partial"):
        current_attempt = current.get("attempt")
        attempt = current_attempt if type(current_attempt) is int else 1
        return start(attempt + 1, "retry")
    lease_expires_at = current.get("processing_lease_expires_at")
    if (
        (retry or recover_stale)
        and status == "processing"
        and type(lease_expires_at) is int
        and lease_expires_at <= now_us // 1_000_000
    ):
        current_attempt = current.get("attempt")
        attempt = current_attempt if type(current_attempt) is int else 1
        return start(attempt + 1, "stale_processing_retry")
    if coalesced_newer_order:
        return {
            "action": "existing",
            "job": current,
            "reason": "same_resume_coalesced",
        }
    return {
        "action": "existing",
        "job": current,
        "reason": "already_admitted",
    }


async def _claim_resume_job_if_current(
    r,
    key: str,
    data: dict,
    *,
    retry: bool,
    recover_stale: bool,
) -> dict:
    """Atomically admit at most one execution for an ordered resume upload."""

    claim_id = data.get("claim_id")
    if not isinstance(claim_id, str) or not claim_id:
        raise ValueError("resume job claim_id must be non-empty")
    payload = json.dumps(data, default=str)
    if hasattr(r, "eval"):
        encoded = await r.eval(
            _CLAIM_RESUME_JOB_SCRIPT,
            1,
            key,
            _TTL_RESUME_JOB,
            payload,
            "1" if retry else "0",
            _RESUME_PROCESSING_LEASE_SECONDS,
            "1" if recover_stale else "0",
        )
        if isinstance(encoded, bytes):
            encoded = encoded.decode()
        # Some lightweight Redis doubles return the integer convention used by
        # the older setter. Keep their failure explicit rather than pretending
        # an existing job was inspected.
        if not isinstance(encoded, str):
            raise TypeError("resume job claim returned an invalid response")
        result = json.loads(encoded)
        if not isinstance(result, dict):
            raise TypeError("resume job claim returned an invalid payload")
        job = result.get("job")
        if isinstance(job, dict) and "claim_started_at_us" in job:
            claim_started_at_us = _resume_claim_started_at_us(
                job["claim_started_at_us"]
            )
            if claim_started_at_us is None:
                raise TypeError("resume job claim returned an invalid ordering token")
            job["claim_started_at_us"] = claim_started_at_us
        return result

    # Production redis-py always takes the Lua path. This mirrors it for the
    # deliberately small in-memory stores used by focused unit tests.
    if hasattr(r, "time"):
        redis_time = await r.time()
        now_seconds = int(redis_time[0])
        now_microseconds = int(redis_time[1])
        now_us = now_seconds * 1_000_000 + now_microseconds
    else:
        # Lightweight stores predating the lease contract may omit Redis TIME.
        # This path never runs in production, where redis-py supplies ``eval``.
        import time

        now_us = time.time_ns() // 1_000
    current_raw = await r.get(key)
    current = json.loads(current_raw) if current_raw else None
    result = _resume_job_claim_transition(
        current,
        data,
        retry=retry,
        recover_stale=recover_stale,
        now_us=now_us,
    )
    if result["action"] == "start":
        await r.setex(
            key,
            _TTL_RESUME_JOB,
            json.dumps(result["job"], default=str),
        )
    return result


async def claim_resume_job(
    person_id: str,
    data: dict,
    *,
    retry: bool = False,
    recover_stale: bool = False,
) -> dict:
    """Claim one execution of a parsed resume, or attach to the existing one.

    ``identity_epoch`` scopes the identity and ``resume_fingerprint`` identifies
    the document; its first admitted ``upload_order`` remains canonical. Every
    started attempt receives a server-generated ``claim_id`` and Redis-time
    ``claim_started_at_us`` ordering token. Replaying an admitted request
    returns ``action='existing'``. ``retry=True`` explicitly reopens a retryable
    error, partial result, or expired processing claim for a user retry.
    ``recover_stale=True`` reclaims only an expired processing claim for the
    durable recovery sweep; it never retries a terminal outcome on its own.
    Reopening atomically replaces the attempt, claim, and ordering token so the
    prior execution can no longer finish it or win a later durable handoff.
    """

    upload_order = data.get("upload_order")
    identity_epoch = data.get("identity_epoch")
    resume_fingerprint = data.get("resume_fingerprint")
    if type(upload_order) is not int or upload_order < 1:
        raise ValueError("resume job upload_order must be a positive integer")
    if type(identity_epoch) is not int or identity_epoch < 0:
        raise ValueError("resume job identity_epoch must be a non-negative integer")
    if not isinstance(resume_fingerprint, str) or not resume_fingerprint:
        raise ValueError("resume job resume_fingerprint must be non-empty")

    incoming = {
        **data,
        "status": "processing",
        "upload_order": upload_order,
        "identity_epoch": identity_epoch,
        "resume_fingerprint": resume_fingerprint,
    }
    # Attempts, leases and claim ids are issued by the admission path, never
    # trusted from callers. A fresh random candidate is harmless on a replay:
    # Lua returns the immutable id already stored with the canonical job.
    incoming.pop("attempt", None)
    incoming.pop("processing_lease_expires_at", None)
    incoming.pop("claim_id", None)
    incoming.pop("claim_started_at_us", None)
    incoming["claim_id"] = secrets.token_hex(32)

    from memory import semantic as semantic_memory

    async with semantic_memory.person_ingestion_guard(
        person_id,
        expected_identity_epoch=identity_epoch,
    ):
        r = _get_redis()
        marker_key = _person_erasure_key(person_id)
        if await r.get(marker_key):
            return {"action": "rejected", "job": None, "reason": "person_erased"}
        job_key = _resume_job_key(person_id)
        result = await _claim_resume_job_if_current(
            r,
            job_key,
            incoming,
            retry=retry,
            recover_stale=recover_stale,
        )
        if await r.get(marker_key):
            await r.delete(job_key)
            return {"action": "rejected", "job": None, "reason": "person_erased"}
        return result


async def _renew_resume_job_lease_if_current(
    r,
    key: str,
    *,
    identity_epoch: int,
    upload_order: int,
    resume_fingerprint: str,
    attempt: int,
    claim_id: str,
) -> bool:
    """Extend one live claim without letting a stale worker revive it."""
    if hasattr(r, "eval"):
        renewed = await r.eval(
            _RENEW_RESUME_JOB_LEASE_SCRIPT,
            1,
            key,
            _TTL_RESUME_JOB,
            _RESUME_PROCESSING_LEASE_SECONDS,
            identity_epoch,
            upload_order,
            resume_fingerprint,
            attempt,
            claim_id,
        )
        return renewed == 1

    # Production redis-py always takes the atomic Lua path. Keep focused test
    # stores behaviorally equivalent without requiring them to implement eval.
    current_raw = await r.get(key)
    if not current_raw:
        return False
    current = json.loads(current_raw)
    if not isinstance(current, dict):
        raise TypeError("stored resume job state is invalid")
    if (
        current.get("status") != "processing"
        or current.get("identity_epoch") != identity_epoch
        or current.get("upload_order") != upload_order
        or current.get("resume_fingerprint") != resume_fingerprint
        or current.get("attempt") != attempt
        or current.get("claim_id") != claim_id
    ):
        return False
    if hasattr(r, "time"):
        redis_time = await r.time()
        now_seconds = int(redis_time[0])
    else:
        import time

        now_seconds = time.time_ns() // 1_000_000_000
    renewed = {
        **current,
        "processing_lease_expires_at": (
            now_seconds + _RESUME_PROCESSING_LEASE_SECONDS
        ),
    }
    await r.setex(key, _TTL_RESUME_JOB, json.dumps(renewed, default=str))
    return True


async def renew_resume_job_lease(
    person_id: str,
    *,
    identity_epoch: int,
    upload_order: int,
    resume_fingerprint: str,
    attempt: int,
    claim_id: str,
) -> bool:
    """Keep an executing resume claim live while its worker still owns it.

    Renewal is an exact compare-and-set over the logical document and the
    cache-issued execution claim. It extends both the processing deadline and
    the Redis key TTL. Missing, terminal, or replaced claims return ``False``
    so their old workers can stop; identity-guard and store failures propagate.
    """
    if type(identity_epoch) is not int or identity_epoch < 0:
        raise ValueError("resume job identity_epoch must be a non-negative integer")
    if type(upload_order) is not int or upload_order < 1:
        raise ValueError("resume job upload_order must be a positive integer")
    if not isinstance(resume_fingerprint, str) or not resume_fingerprint:
        raise ValueError("resume job resume_fingerprint must be non-empty")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("resume job attempt must be a positive integer")
    if not isinstance(claim_id, str) or not claim_id:
        raise ValueError("resume job claim_id must be non-empty")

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
        renewed = await _renew_resume_job_lease_if_current(
            r,
            job_key,
            identity_epoch=identity_epoch,
            upload_order=upload_order,
            resume_fingerprint=resume_fingerprint,
            attempt=attempt,
            claim_id=claim_id,
        )
        if not renewed:
            return False
        if await r.get(marker_key):
            await r.delete(job_key)
            return False
        return True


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
    write_data = data
    existing_raw = await r.get(key)
    incoming_has_claim_id = "claim_id" in data
    incoming_claim_value = data.get("claim_id")
    if incoming_has_claim_id and (
        not isinstance(incoming_claim_value, str) or not incoming_claim_value
    ):
        return False
    incoming_claim_id = incoming_claim_value if incoming_has_claim_id else ""
    if not existing_raw and incoming_has_claim_id:
        return False
    if existing_raw:
        try:
            existing = json.loads(existing_raw)
        except (TypeError, json.JSONDecodeError):
            existing = {}
        existing_has_claim_id = "claim_id" in existing
        existing_claim_value = existing.get("claim_id")
        if existing_has_claim_id and (
            not isinstance(existing_claim_value, str) or not existing_claim_value
        ):
            return False
        existing_claim_id = existing_claim_value if existing_has_claim_id else ""
        if (incoming_has_claim_id or existing_has_claim_id) and (
            not incoming_has_claim_id
            or not existing_has_claim_id
            or incoming_claim_id != existing_claim_id
        ):
            return False
        if incoming_has_claim_id:
            write_data = {**data}
            if "claim_started_at_us" in existing:
                write_data["claim_started_at_us"] = existing[
                    "claim_started_at_us"
                ]
            else:
                write_data.pop("claim_started_at_us", None)
        existing_order = existing.get("upload_order")
        existing_epoch = existing.get("identity_epoch")
        incoming_epoch = data["identity_epoch"]
        if type(existing_epoch) is not int:
            existing_epoch = 0
        if incoming_has_claim_id and (
            type(existing_order) is not int
            or existing_epoch != incoming_epoch
            or existing_order != upload_order
        ):
            return False
        if existing_epoch > incoming_epoch:
            return False
        same_epoch = existing_epoch == incoming_epoch
        if same_epoch and type(existing_order) is int and existing_order > upload_order:
            return False
        if (
            same_epoch
            and type(existing_order) is int
            and existing_order == upload_order
        ):
            existing_fingerprint = str(existing.get("resume_fingerprint") or "")
            incoming_fingerprint = str(data.get("resume_fingerprint") or "")
            if incoming_has_claim_id and (
                not existing_fingerprint
                or existing_fingerprint != incoming_fingerprint
            ):
                return False
            if (
                not incoming_has_claim_id
                and existing_fingerprint
                and existing_fingerprint != incoming_fingerprint
            ):
                return False
            existing_attempt = existing.get("attempt")
            incoming_attempt = data.get("attempt")
            if incoming_has_claim_id and (
                type(existing_attempt) is not int
                or existing_attempt != incoming_attempt
            ):
                return False
            if (
                not incoming_has_claim_id
                and type(existing_attempt) is int
                and existing_attempt != incoming_attempt
            ):
                return False
            if _resume_job_status_rank(
                str(existing.get("status") or "")
            ) > _resume_job_status_rank(str(data.get("status") or "")):
                return False
    await r.setex(key, _TTL_RESUME_JOB, json.dumps(write_data, default=str))
    return True


async def set_resume_job(person_id: str, data: dict) -> bool:
    """Record only the current upload's state while honoring erasure.

    The marker checks bracket the atomic, upload-ordered write.  If erasure
    lands between them, compensating deletion is strict: failure propagates so
    privacy cleanup is never reported as complete on an assumption. Claimed
    jobs additionally require the exact live claim id; losing the cache key
    fails closed instead of letting a late worker recreate it.
    """
    identity_epoch = data.get("identity_epoch")
    if type(identity_epoch) is not int or identity_epoch < 0:
        return False
    if "claim_id" in data and (
        not isinstance(data["claim_id"], str) or not data["claim_id"]
    ):
        return False
    if "claim_id" in data and (
        not isinstance(data.get("resume_fingerprint"), str)
        or not data["resume_fingerprint"]
        or type(data.get("attempt")) is not int
        or data["attempt"] < 1
    ):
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
    """Return the current job, without disguising store failure as no job.

    A missing or erased job is a legitimate ``None``. Redis failures and
    malformed stored state propagate so the status endpoint returns a failed
    request that its polling client can retry instead of a false ``no_job``.
    """
    r = _get_redis()
    erased, value = await _read_person_keys(
        r,
        person_id,
        _resume_job_key(person_id),
    )
    if erased:
        return None
    if value is None:
        return None
    job = json.loads(value)
    if not isinstance(job, dict):
        raise TypeError("stored resume job state is invalid")
    return job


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
    """Best-effort profile invalidation that preserves resume job status."""
    try:
        if expected_identity_epoch is None:
            await _delete_person_cache_keys(person_id, include_resume_job=False)
        else:
            from memory import semantic as semantic_memory

            async with semantic_memory.person_ingestion_guard(
                person_id,
                expected_identity_epoch=expected_identity_epoch,
            ):
                await _delete_person_cache_keys(
                    person_id,
                    include_resume_job=False,
                )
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
