from __future__ import annotations

import os
from datetime import datetime, timezone

from ..billing.store import get_status
from .limits import PLAN_LIMITS, METERED, limit_for, model_for_plan

REDIS_URL = os.environ.get("REDIS_URL", "")

try:
    import redis.asyncio as _aioredis
except Exception:  # pragma: no cover
    _aioredis = None


class QuotaExceeded(Exception):
    def __init__(self, metric: str, limit, plan: str):
        self.metric, self.limit, self.plan = metric, limit, plan
        super().__init__(f"quota exceeded for {metric} (limit {limit} on {plan})")


def _redis():
    if _aioredis and REDIS_URL:
        return _aioredis.from_url(REDIS_URL, decode_responses=True)
    return None


def _key(person_id: str, metric: str) -> tuple[str, int | None]:
    now = datetime.now(timezone.utc)
    if metric.endswith("_daily"):
        return f"usage:{person_id}:{metric}:{now:%Y-%m-%d}", 60 * 60 * 25
    if metric.endswith("_monthly"):
        return f"usage:{person_id}:{metric}:{now:%Y-%m}", 60 * 60 * 24 * 32
    return f"usage:{person_id}:{metric}", None  # lifetime


async def current_plan(person_id: str) -> str:
    return (await get_status(person_id)).get("plan", "free")


async def coaching_model_for(person_id: str) -> str:
    plan = await current_plan(person_id)
    return model_for_plan(plan)


async def check_and_consume(person_id: str, metric: str, amount: int = 1) -> None:
    """
    Enforce a plan limit for one metered action, then consume it. Raises
    QuotaExceeded if over. Fail-open only when Redis is absent (dev).
    """
    plan = await current_plan(person_id)
    limit = limit_for(plan, metric)

    if limit is None:
        return  # unlimited
    if isinstance(limit, bool):
        if not limit:
            raise QuotaExceeded(metric, limit, plan)
        return  # feature enabled

    r = _redis()
    if r is None:
        return  # no Redis in dev → don't block
    key, ttl = _key(person_id, metric)
    try:
        used = await r.incrby(key, amount)
        if ttl and used == amount:
            await r.expire(key, ttl)
        if used > int(limit):
            await r.decrby(key, amount)  # roll back the over-limit increment
            raise QuotaExceeded(metric, limit, plan)
    finally:
        await r.aclose()


async def feature_allowed(person_id: str, feature: str) -> bool:
    plan = await current_plan(person_id)
    return bool(limit_for(plan, feature))


async def _used(person_id: str, metric: str) -> int:
    r = _redis()
    if r is None:
        return 0
    try:
        key, _ = _key(person_id, metric)
        v = await r.get(key)
        return int(v) if v else 0
    finally:
        await r.aclose()


async def voice_allowance(person_id: str) -> dict:
    """Can this person start a voice call, and how many minutes remain this month?"""
    plan = await current_plan(person_id)
    limit = limit_for(plan, "voice_minutes_monthly")
    if limit is None:
        return {"allowed": True, "remaining": None, "limit": None, "plan": plan}
    if not limit:  # 0 → not on plan
        return {"allowed": False, "remaining": 0, "limit": 0, "plan": plan}
    used = await _used(person_id, "voice_minutes_monthly")
    remaining = max(0, int(limit) - used)
    return {"allowed": remaining > 0, "remaining": remaining, "limit": int(limit), "plan": plan}


async def consume_minutes(person_id: str, minutes: float) -> None:
    """Record voice minutes used this month (rounded up, min 1). Best-effort."""
    mins = max(1, int(minutes + 0.999))
    r = _redis()
    if r is not None:
        try:
            key, ttl = _key(person_id, "voice_minutes_monthly")
            used = await r.incrby(key, mins)
            if ttl and used == mins:
                await r.expire(key, ttl)
        finally:
            await r.aclose()


async def get_usage(person_id: str) -> dict:
    """{used, limit} per metered metric — powers the 'X of Y used' UI."""
    plan = await current_plan(person_id)
    r = _redis()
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
    finally:
        if r is not None:
            await r.aclose()
    return {"plan": plan, "usage": out, "whatsapp": bool(PLAN_LIMITS.get(plan, {}).get("whatsapp"))}
