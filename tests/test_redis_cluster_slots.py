import hashlib

import pytest
from redis.cluster import key_slot
from redis.exceptions import ResponseError

from brain_api.entitlements import usage


def _slot(key: str) -> int:
    return key_slot(key.encode("utf-8"))


def test_atomic_usage_keys_share_the_existing_erasure_marker_slot():
    person_id = "person-with-{braces}-and-unicode-✓"
    replay_hash = hashlib.sha256(b"request-1").hexdigest()
    usage_key, _ = usage._key(person_id, "chat_daily")
    keys = {
        usage._erasure_key(person_id),
        usage_key,
        usage._usage_request_key(person_id, "chat_daily", replay_hash),
        usage._voice_finalized_key(person_id, "voice-session-1"),
    }

    assert len({_slot(key) for key in keys}) == 1
    assert usage._erasure_key(person_id) == (
        "privacy_erased:"
        + hashlib.sha256(person_id.encode("utf-8")).hexdigest()
    )


class _CapturingRedis:
    def __init__(self, result=1):
        self.result = result
        self.eval_keys = []
        self.delete_calls = []
        self.closed = False

    async def eval(self, _script, key_count, *args):
        self.eval_keys.append(list(args[:key_count]))
        return self.result

    async def set(self, _key, _value):
        return True

    async def scan_iter(self, *, match, count):
        del match, count
        for key in (
            "usage:person-1:chat_daily:legacy",
            usage._key("person-1", "chat_daily")[0],
        ):
            yield key

    async def get(self, _key):
        return None

    async def delete(self, *keys):
        self.delete_calls.append(keys)
        return len(keys)

    async def aclose(self):
        self.closed = True


class _ClusterGuardRedis:
    """Minimal Redis Cluster stand-in that rejects cross-slot Lua calls."""

    def __init__(self, *, tombstones=()):
        self.tombstones = set(tombstones)
        self.eval_keys = []
        self.blocked_evals = []
        self.close_count = 0

    async def eval(self, _script, key_count, *args):
        keys = list(args[:key_count])
        if len({_slot(key) for key in keys}) != 1:
            raise ResponseError("CROSSSLOT Keys in request don't hash to the same slot")
        self.eval_keys.append(keys)
        if keys[0] in self.tombstones:
            self.blocked_evals.append(keys)
            return -1
        return 1

    async def aclose(self):
        self.close_count += 1


@pytest.mark.asyncio
async def test_check_and_release_pass_only_same_slot_keys_to_lua(monkeypatch):
    redis = _CapturingRedis()

    async def plan(_person_id):
        return "free"

    monkeypatch.setattr(usage, "current_plan", plan)
    monkeypatch.setattr(usage, "limit_for", lambda _plan, _metric: 10)
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    assert await usage.check_and_consume(
        "person-1",
        "chat_daily",
        idempotency_key="request-1",
    ) is True
    assert await usage.release_consumption(
        "person-1",
        "chat_daily",
        "request-1",
    ) is True

    assert len(redis.eval_keys) == 2
    for keys in redis.eval_keys:
        assert len({_slot(key) for key in keys}) == 1
    assert redis.closed is True


@pytest.mark.asyncio
async def test_every_usage_lua_path_is_redis_cluster_safe(monkeypatch):
    redis = _ClusterGuardRedis()

    async def plan(_person_id):
        return "free"

    monkeypatch.setattr(usage, "current_plan", plan)
    monkeypatch.setattr(usage, "limit_for", lambda _plan, _metric: 10)
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    assert await usage.check_and_consume("person-1", "chat_daily") is True
    assert await usage.check_and_consume(
        "person-1",
        "chat_daily",
        idempotency_key="request-1",
    ) is True
    assert await usage.release_consumption(
        "person-1",
        "chat_daily",
        "request-1",
    ) is True
    await usage.consume_minutes("person-1", 1.2)
    assert await usage.consume_minutes_once(
        "person-1",
        "voice-session-1",
        1.2,
    ) is True

    assert [len(keys) for keys in redis.eval_keys] == [2, 3, 2, 2, 3]
    assert redis.close_count == 5


@pytest.mark.asyncio
async def test_legacy_erasure_tombstone_still_blocks_usage_writes(monkeypatch):
    person_id = "person-1"
    erasure_key = usage._erasure_key(person_id)
    redis = _ClusterGuardRedis(tombstones={erasure_key})

    async def plan(_person_id):
        return "free"

    monkeypatch.setattr(usage, "current_plan", plan)
    monkeypatch.setattr(usage, "limit_for", lambda _plan, _metric: 10)
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    with pytest.raises(usage.QuotaExceeded) as plain_error:
        await usage.check_and_consume(person_id, "chat_daily")
    with pytest.raises(usage.QuotaExceeded) as replay_error:
        await usage.check_and_consume(
            person_id,
            "chat_daily",
            idempotency_key="request-1",
        )
    await usage.consume_minutes(person_id, 1.2)
    assert await usage.consume_minutes_once(
        person_id,
        "voice-session-1",
        1.2,
    ) is False

    assert plain_error.value.plan == "erased"
    assert replay_error.value.plan == "erased"
    assert len(redis.blocked_evals) == 4
    assert all(keys[0] == erasure_key for keys in redis.blocked_evals)


@pytest.mark.asyncio
async def test_erasure_uses_single_key_deletes_across_legacy_slots(monkeypatch):
    redis = _CapturingRedis()
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    removed = await usage.erase_person_data("person-1")

    assert removed == 2
    assert len(redis.delete_calls) == 2
    assert all(len(keys) == 1 for keys in redis.delete_calls)
    assert redis.closed is True
