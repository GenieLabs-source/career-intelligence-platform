from __future__ import annotations

import fnmatch
import json
from contextlib import asynccontextmanager

import pytest

from career_dna_service import cache
from memory import semantic


class _MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str) -> bool:
        self.values[key] = value
        return True

    async def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, set()))

    async def scan_iter(self, *, match: str, count: int):
        del count
        for key in sorted(set(self.values) | set(self.sets)):
            if fnmatch.fnmatch(key, match):
                yield key

    async def delete(self, key: str) -> int:
        existed = key in self.values or key in self.sets
        self.values.pop(key, None)
        self.sets.pop(key, None)
        return int(existed)


def _seed_person_cache(redis: _MemoryRedis, person_id: str) -> tuple[str, str, str]:
    profile_key = cache._key("career_dna", pid=person_id)
    entitlements_key = cache._key("entitlements", pid=person_id)
    resume_job_key = cache._resume_job_key(person_id)
    index_key = cache._person_key_index(person_id)

    redis.values.update({
        profile_key: json.dumps({"person_id": person_id}),
        entitlements_key: json.dumps({"plan": "free"}),
        resume_job_key: json.dumps({
            "status": "processing",
            "upload_order": 1,
            "identity_epoch": 7,
        }),
    })
    # Include the resume job in the index to prove refresh invalidation keeps
    # it even when stale cache metadata says it is a generic profile key.
    redis.sets[index_key] = {profile_key, entitlements_key, resume_job_key}
    return profile_key, entitlements_key, resume_job_key


@pytest.mark.asyncio
async def test_profile_invalidation_preserves_active_resume_job(monkeypatch):
    redis = _MemoryRedis()
    person_id = "person-1"
    profile_key, entitlements_key, resume_job_key = _seed_person_cache(
        redis,
        person_id,
    )
    guard_events: list[str] = []

    @asynccontextmanager
    async def guard(_person_id: str, *, expected_identity_epoch: int | None = None):
        assert _person_id == person_id
        assert expected_identity_epoch == 7
        guard_events.append("enter")
        yield expected_identity_epoch
        guard_events.append("exit")

    monkeypatch.setattr(cache, "_get_redis", lambda: redis)
    monkeypatch.setattr(semantic, "person_ingestion_guard", guard)

    await cache.invalidate_person(person_id, expected_identity_epoch=7)

    assert guard_events == ["enter", "exit"]
    assert profile_key not in redis.values
    assert entitlements_key not in redis.values
    assert cache._person_key_index(person_id) not in redis.sets
    assert json.loads(redis.values[resume_job_key])["status"] == "processing"


@pytest.mark.asyncio
async def test_resume_job_read_does_not_turn_redis_failure_into_no_job(monkeypatch):
    class _UnavailableRedis(_MemoryRedis):
        async def get(self, key: str) -> str | None:
            del key
            raise ConnectionError("redis unavailable")

    monkeypatch.setattr(cache, "_get_redis", lambda: _UnavailableRedis())

    with pytest.raises(ConnectionError, match="redis unavailable"):
        await cache.get_resume_job("person-1")


@pytest.mark.asyncio
async def test_resume_job_read_does_not_turn_malformed_state_into_no_job(monkeypatch):
    redis = _MemoryRedis()
    redis.values[cache._resume_job_key("person-1")] = "malformed job"
    monkeypatch.setattr(cache, "_get_redis", lambda: redis)

    with pytest.raises(json.JSONDecodeError):
        await cache.get_resume_job("person-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["null", "[]", '"processing"', ""])
async def test_resume_job_read_rejects_valid_json_that_is_not_a_job(
    monkeypatch,
    stored,
):
    redis = _MemoryRedis()
    redis.values[cache._resume_job_key("person-1")] = stored
    monkeypatch.setattr(cache, "_get_redis", lambda: redis)

    with pytest.raises((TypeError, json.JSONDecodeError)):
        await cache.get_resume_job("person-1")


@pytest.mark.asyncio
async def test_erasure_hides_stale_resume_job_without_reading_it(monkeypatch):
    redis = _MemoryRedis()
    person_id = "person-1"
    job_key = cache._resume_job_key(person_id)
    redis.values.update({
        cache._person_erasure_key(person_id): "1",
        job_key: "malformed stale job",
    })
    monkeypatch.setattr(cache, "_get_redis", lambda: redis)

    assert await cache.get_resume_job(person_id) is None


@pytest.mark.asyncio
async def test_erasure_removes_resume_job_and_keeps_privacy_barrier(monkeypatch):
    redis = _MemoryRedis()
    person_id = "person-1"
    _, _, resume_job_key = _seed_person_cache(redis, person_id)
    marker_key = cache._person_erasure_key(person_id)
    monkeypatch.setattr(cache, "_get_redis", lambda: redis)

    await cache.erase_person(person_id)

    assert resume_job_key not in redis.values
    assert redis.values[marker_key] == "1"


@pytest.mark.asyncio
async def test_reactivation_removes_resume_job_before_lifting_barrier(monkeypatch):
    redis = _MemoryRedis()
    person_id = "person-1"
    _, _, resume_job_key = _seed_person_cache(redis, person_id)
    marker_key = cache._person_erasure_key(person_id)
    redis.values[marker_key] = "1"
    monkeypatch.setattr(cache, "_get_redis", lambda: redis)

    await cache.reactivate_person(person_id)

    assert resume_job_key not in redis.values
    assert marker_key not in redis.values
