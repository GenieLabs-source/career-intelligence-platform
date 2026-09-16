from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone

from ..billing.store import get_status
from .limits import METERED, limit_for, model_for_plan

REDIS_URL = os.environ.get("REDIS_URL", "")

try:
    import redis.asyncio as _aioredis
except Exception:  # pragma: no cover
    _aioredis = None


class QuotaExceeded(Exception):
    def __init__(self, metric: str, limit, plan: str):
        self.metric, self.limit, self.plan = metric, limit, plan
        super().__init__(f"quota exceeded for {metric} (limit {limit} on {plan})")


class UsageStoreUnavailable(RuntimeError):
    """Metered entitlement state could not be read or updated reliably."""


def _redis_required() -> bool:
    return os.environ.get("BRAIN_ENV", "development").strip().lower() in {
        "staging",
        "production",
    }


def _redis():
    if _aioredis and REDIS_URL:
        return _aioredis.from_url(REDIS_URL, decode_responses=True)
    return None


def _metering_redis():
    try:
        client = _redis()
    except Exception as exc:
        raise UsageStoreUnavailable("usage store unavailable") from exc
    if client is None and _redis_required():
        raise UsageStoreUnavailable("Redis is required for metered entitlements")
    return client


def _erasure_key(person_id: str) -> str:
    subject_hash = hashlib.sha256(person_id.encode()).hexdigest()
    return f"privacy_erased:{subject_hash}"


def _person_slot_tag(person_id: str) -> str:
    # The existing erasure marker has no Redis hash tag, so Redis hashes its
    # entire key. Reusing that exact key as the tag payload places every other
    # person-scoped key in the same cluster slot without changing the durable
    # erasure marker's name or weakening its fail-closed semantics.
    return f"{{{_erasure_key(person_id)}}}"


def _key(person_id: str, metric: str) -> tuple[str, int | None]:
    now = datetime.now(timezone.utc)
    prefix = f"usage:{_person_slot_tag(person_id)}:{person_id}:{metric}"
    if metric.endswith("_daily"):
        return f"{prefix}:{now:%Y-%m-%d}", 60 * 60 * 25
    if metric.endswith("_monthly"):
        return f"{prefix}:{now:%Y-%m}", 60 * 60 * 24 * 32
    return prefix, None  # lifetime


def _usage_request_key(person_id: str, metric: str, replay_hash: str) -> str:
    return (
        f"usage_request:{_person_slot_tag(person_id)}:"
        f"{person_id}:{metric}:{replay_hash}"
    )


def _voice_finalized_key(person_id: str, session_id: str) -> str:
    return f"voice_finalized:{_person_slot_tag(person_id)}:{session_id}"


async def current_plan(person_id: str) -> str:
    return (await get_status(person_id)).get("plan", "free")


async def check_and_consume(
    person_id: str,
    metric: str,
    amount: int = 1,
    *,
    idempotency_key: str | None = None,
) -> bool:
    """
    Enforce a plan limit for one metered action, then consume it. Raises
    QuotaExceeded if over. A missing Redis is tolerated only in local/test
    environments; staging and production fail closed.
    """
    plan = await current_plan(person_id)
    limit = limit_for(plan, metric)

    if limit is None:
        return False  # unlimited
    if isinstance(limit, bool):
        if not limit:
            raise QuotaExceeded(metric, limit, plan)
        return False  # feature enabled

    r = _metering_redis()
    if r is None:
        return False  # no Redis in dev → don't block
    key, ttl = _key(person_id, metric)
    if idempotency_key:
        replay_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
        replay_key = _usage_request_key(person_id, metric, replay_hash)
        replay_ttl = ttl or (60 * 60 * 24 * 120)
        script = """
        if redis.call('EXISTS', KEYS[1]) == 1 then
          return -1
        end
        if redis.call('EXISTS', KEYS[2]) == 1 then
          return 0
        end
        local used = tonumber(redis.call('GET', KEYS[3]) or '0')
        if used + tonumber(ARGV[1]) > tonumber(ARGV[2]) then
          return -2
        end
        redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[4])
        used = redis.call('INCRBY', KEYS[3], ARGV[1])
        if tonumber(ARGV[5]) > 0 and used == tonumber(ARGV[1]) then
          redis.call('EXPIRE', KEYS[3], ARGV[5])
        end
        return 1
        """
        try:
            consumed = int(await r.eval(
                script,
                3,
                _erasure_key(person_id),
                replay_key,
                key,
                amount,
                int(limit),
                person_id,
                replay_ttl,
                ttl or 0,
            ))
            if consumed == -1:
                raise QuotaExceeded(metric, 0, "erased")
            if consumed == -2:
                raise QuotaExceeded(metric, limit, plan)
            return consumed > 0
        except QuotaExceeded:
            raise
        except Exception as exc:
            raise UsageStoreUnavailable("usage reservation unavailable") from exc
        finally:
            await r.aclose()
    script = """
    if redis.call('EXISTS', KEYS[1]) == 1 then
      return -1
    end
    local used = redis.call('INCRBY', KEYS[2], ARGV[1])
    if tonumber(ARGV[2]) > 0 and used == tonumber(ARGV[1]) then
      redis.call('EXPIRE', KEYS[2], ARGV[2])
    end
    if used > tonumber(ARGV[3]) then
      redis.call('DECRBY', KEYS[2], ARGV[1])
    end
    return used
    """
    try:
        used = int(await r.eval(
            script,
            2,
            _erasure_key(person_id),
            key,
            amount,
            ttl or 0,
            int(limit),
        ))
        if used < 0:
            raise QuotaExceeded(metric, 0, "erased")
        if used > int(limit):
            raise QuotaExceeded(metric, limit, plan)
        return True
    except QuotaExceeded:
        raise
    except Exception as exc:
        raise UsageStoreUnavailable("usage reservation unavailable") from exc
    finally:
        await r.aclose()


async def feature_allowed(person_id: str, feature: str) -> bool:
    plan = await current_plan(person_id)
    return bool(limit_for(plan, feature))


async def release_consumption(
    person_id: str,
    metric: str,
    idempotency_key: str | None,
    amount: int = 1,
) -> bool:
    """Refund one failed idempotent reservation, at most once."""
    if not idempotency_key:
        return False
    r = _metering_redis()
    if r is None:
        return False
    usage_key, _ = _key(person_id, metric)
    replay_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
    replay_key = _usage_request_key(person_id, metric, replay_hash)
    script = """
    if redis.call('EXISTS', KEYS[1]) == 1 then
      return -1
    end
    if redis.call('EXISTS', KEYS[2]) == 0 then
      return 0
    end
    redis.call('DEL', KEYS[2])
    local used = redis.call('DECRBY', KEYS[3], ARGV[1])
    if used <= 0 then
      redis.call('DEL', KEYS[3])
    end
    return 1
    """
    try:
        released = int(await r.eval(
            script,
            3,
            _erasure_key(person_id),
            replay_key,
            usage_key,
            amount,
        ))
        return released > 0
    except Exception as exc:
        raise UsageStoreUnavailable("usage release unavailable") from exc
    finally:
        await r.aclose()


async def _used(person_id: str, metric: str) -> int:
    r = _metering_redis()
    if r is None:
        return 0
    try:
        key, _ = _key(person_id, metric)
        v = await r.get(key)
        return int(v) if v else 0
    except Exception as exc:
        raise UsageStoreUnavailable("usage lookup unavailable") from exc
    finally:
        await r.aclose()


async def voice_allowance(person_id: str) -> dict:
    """Can this person start a voice call, and how many minutes remain this month?"""
    plan = await current_plan(person_id)
    limit = limit_for(plan, "voice_minutes_monthly")
    # Read the usage store before deciding. In production this prevents an
    # unreachable Redis from being mistaken for zero usage or unlimited voice.
    used = await _used(person_id, "voice_minutes_monthly")
    if limit is None:
        return {"allowed": True, "remaining": None, "limit": None, "plan": plan}
    if not limit:  # 0 → not on plan
        return {"allowed": False, "remaining": 0, "limit": 0, "plan": plan}
    remaining = max(0, int(limit) - used)
    return {"allowed": remaining > 0, "remaining": remaining, "limit": int(limit), "plan": plan}


async def consume_minutes(person_id: str, minutes: float) -> None:
    """Record voice minutes used this month (rounded up, min 1). Best-effort."""
    mins = max(1, int(minutes + 0.999))
    r = _metering_redis()
    if r is not None:
        script = """
        if redis.call('EXISTS', KEYS[1]) == 1 then
          return -1
        end
        local used = redis.call('INCRBY', KEYS[2], ARGV[1])
        if tonumber(ARGV[2]) > 0 and used == tonumber(ARGV[1]) then
          redis.call('EXPIRE', KEYS[2], ARGV[2])
        end
        return used
        """
        try:
            key, ttl = _key(person_id, "voice_minutes_monthly")
            await r.eval(
                script,
                2,
                _erasure_key(person_id),
                key,
                mins,
                ttl or 0,
            )
        except Exception as exc:
            raise UsageStoreUnavailable("voice usage update unavailable") from exc
        finally:
            await r.aclose()


async def consume_minutes_once(
    person_id: str,
    session_id: str,
    minutes: float,
) -> bool:
    """Atomically finalize one voice session and increment monthly usage once."""
    mins = max(1, int(minutes + 0.999))
    r = _metering_redis()
    if r is None:
        return False
    usage_key, usage_ttl = _key(person_id, "voice_minutes_monthly")
    finalization_key = _voice_finalized_key(person_id, session_id)
    script = """
    if redis.call('EXISTS', KEYS[1]) == 1 then
      return -1
    end
    if redis.call('EXISTS', KEYS[2]) == 1 then
      return 0
    end
    redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
    local used = redis.call('INCRBY', KEYS[3], ARGV[3])
    if tonumber(ARGV[4]) > 0 and used == tonumber(ARGV[3]) then
      redis.call('EXPIRE', KEYS[3], ARGV[4])
    end
    return 1
    """
    try:
        recorded = await r.eval(
            script,
            3,
            _erasure_key(person_id),
            finalization_key,
            usage_key,
            person_id,
            60 * 60 * 24 * 120,
            mins,
            usage_ttl or 0,
        )
        return int(recorded) > 0
    except Exception as exc:
        raise UsageStoreUnavailable("voice usage update unavailable") from exc
    finally:
        await r.aclose()


async def get_usage(person_id: str) -> dict:
    """{used, limit} per metered metric — powers the 'X of Y used' UI."""
    plan = await current_plan(person_id)
    r = _metering_redis()
    out: dict[str, dict] = {}
    try:
        for metric in METERED:
            limit = limit_for(plan, metric)
            used = 0
            if r is not None and limit not in (None,) and not isinstance(limit, bool):
                key, _ = _key(person_id, metric)
                v = await r.get(key)
                used = int(v) if v else 0
            out[metric] = {"used": used, "limit": limit}
    except Exception as exc:
        raise UsageStoreUnavailable("usage lookup unavailable") from exc
    finally:
        if r is not None:
            await r.aclose()
    return {
        "plan": plan,
        "usage": out,
        "whatsapp": bool(limit_for(plan, "whatsapp")),
    }


async def _person_usage_keys(r, person_id: str) -> set[str]:
    """Discover every Redis usage record owned by one person."""
    keys: set[str] = set()
    legacy_usage_prefix = f"usage:{person_id}:"
    usage_prefix = f"usage:{_person_slot_tag(person_id)}:{person_id}:"
    async for key in r.scan_iter(match="usage:*", count=100):
        if str(key).startswith((legacy_usage_prefix, usage_prefix)):
            keys.add(str(key))
    replay_patterns = (
        f"usage_request:{person_id}:*",
        f"usage_request:{_person_slot_tag(person_id)}:{person_id}:*",
    )
    for replay_pattern in replay_patterns:
        async for key in r.scan_iter(match=replay_pattern, count=100):
            keys.add(str(key))

    for pattern in (
        "voice_finalized:*",
        "voice_session:*",
        "voice_finalization:*",
    ):
        async for key in r.scan_iter(match=pattern, count=100):
            value = await r.get(key)
            if pattern == "voice_finalized:*":
                owned = value == person_id
            else:
                try:
                    payload = json.loads(value) if value else {}
                except (TypeError, ValueError):
                    payload = {}
                owned = (
                    isinstance(payload, dict)
                    and str(payload.get("person_id") or "") == person_id
                )
            if owned:
                keys.add(str(key))
    return keys


def _person_data_redis():
    r = _redis()
    if r is None and _redis_required():
        raise RuntimeError("Redis is required for account privacy state")
    return r


async def erase_person_data(person_id: str) -> int:
    """Delete all person-scoped usage and voice-accounting records from Redis."""
    if not person_id:
        return 0
    r = _person_data_redis()
    if r is None:
        return 0

    try:
        from ..cache import person_cache_keys

        await r.set(_erasure_key(person_id), "1")
        keys = await _person_usage_keys(r, person_id)
        # Redis Cluster rejects a multi-key DEL when the collected legacy and
        # tagged records span slots. Account erasure is rare and correctness is
        # more important than saving these few round trips.
        # Profile narratives are Redis person data too.  Sweep their
        # predictable keys without changing this function's historical return
        # value, which counts usage/voice records.
        all_keys = keys | set(person_cache_keys(person_id))
        for key in sorted(all_keys):
            await r.delete(key)
        return len(keys)
    finally:
        await r.aclose()


async def _clear_person_data(r, person_id: str) -> int:
    """Clear Brain-owned person data using an already-owned Redis client."""
    from ..cache import person_cache_keys

    keys = await _person_usage_keys(r, person_id)
    all_keys = keys | set(person_cache_keys(person_id))
    for key in sorted(all_keys):
        await r.delete(key)
    return len(keys)


async def prepare_person_reactivation(person_id: str) -> int:
    """Establish the Brain barrier and clear stale state before Career cleanup.

    The marker deliberately remains set.  This is phase one of reactivation:
    callers must only invoke :func:`finalize_person_reactivation` after the
    Career service has completed its own defensive cleanup successfully.
    """
    if not person_id:
        return 0
    r = _person_data_redis()
    if r is None:
        return 0

    try:
        await r.set(_erasure_key(person_id), "1")
        return await _clear_person_data(r, person_id)
    finally:
        await r.aclose()


async def finalize_person_reactivation(person_id: str) -> int:
    """Re-sweep Brain state and remove its barrier as the final Redis write.

    Re-establishing the marker makes this operation independently retryable,
    including recovery from older deployments that lifted it prematurely.
    Any cleanup or final-delete failure leaves (or restores) the barrier.
    """
    if not person_id:
        return 0
    r = _person_data_redis()
    if r is None:
        return 0

    try:
        marker = _erasure_key(person_id)
        await r.set(marker, "1")
        removed = await _clear_person_data(r, person_id)
        # This must remain the last Redis mutation: usage writers test the
        # marker atomically, so no write can land between the sweep and lift.
        await r.delete(marker)
        return removed
    finally:
        await r.aclose()


async def reactivate_person_data(person_id: str) -> int:
    """Compatibility wrapper for an all-Brain two-phase reactivation."""
    removed = await prepare_person_reactivation(person_id)
    removed += await finalize_person_reactivation(person_id)
    return removed


# ── Ported from Updated-Starity-Merged ──

async def coaching_model_for(person_id: str) -> str:
    plan = await current_plan(person_id)
    return model_for_plan(plan)
