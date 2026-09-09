from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from brain_api import cache, main, privacy_erasure, profile_intelligence
from brain_api.cache import redis_cache


async def _allow(*_args, **_kwargs):
    return None


@pytest.fixture(autouse=True)
def _stable_identity_epoch(monkeypatch):
    async def current(_person_id):
        return 0

    async def require(_person_id, expected_epoch):
        assert expected_epoch == 0

    monkeypatch.setattr(privacy_erasure, "person_identity_epoch", current)
    monkeypatch.setattr(privacy_erasure, "require_person_identity_epoch", require)


@pytest.mark.asyncio
async def test_profile_intelligence_cache_is_versioned_by_source_profile(monkeypatch):
    current_profile = {"roles": [{"title": "Engineer"}], "skills": []}
    stored: dict[str, object] = {}
    builds: list[str] = []

    async def fetch(_person_id):
        return current_profile

    async def build(profile):
        title = profile["roles"][0]["title"]
        builds.append(title)
        return {
            "executive_summary": f"Summary for {title}",
            "recruiter_pitch": "",
            "leadership_summary": "",
        }

    async def get_cached(_person_id, *, source_digest):
        if stored.get("source_digest") == source_digest:
            return stored.get("result")
        return None

    async def set_cached(
        _person_id,
        result,
        *,
        source_digest,
        expected_identity_epoch,
    ):
        assert expected_identity_epoch == 0
        stored.update(source_digest=source_digest, result=result)

    monkeypatch.setattr(main, "_require_person_owner", _allow)
    monkeypatch.setattr(main, "_finish_person_read", _allow)
    monkeypatch.setattr(main, "_fetch_full_career_dna_profile", fetch)
    monkeypatch.setattr(profile_intelligence, "build", build)
    monkeypatch.setattr(cache, "get_profile_intelligence", get_cached)
    monkeypatch.setattr(cache, "set_profile_intelligence", set_cached)

    first = await main.brain_profile_intelligence("person-1", request=object())
    second = await main.brain_profile_intelligence("person-1", request=object())
    current_profile = {"roles": [{"title": "Staff Engineer"}], "skills": []}
    third = await main.brain_profile_intelligence("person-1", request=object())

    assert first == second
    assert third["executive_summary"] == "Summary for Staff Engineer"
    assert builds == ["Engineer", "Staff Engineer"]


@pytest.mark.asyncio
async def test_profile_cache_write_is_removed_if_erasure_wins_the_race(monkeypatch):
    read_checks = 0
    invalidated: list[str] = []

    async def fetch(_person_id):
        return {"roles": [{"title": "Engineer"}]}

    async def build(_profile):
        return {
            "executive_summary": "Private narrative",
            "recruiter_pitch": "",
            "leadership_summary": "",
        }

    async def no_cached(*_args, **_kwargs):
        return None

    async def store(*_args, **_kwargs):
        return None

    async def finish(_request, _person_id):
        nonlocal read_checks
        read_checks += 1
        if read_checks == 3:
            raise HTTPException(status_code=410, detail="erased")

    async def invalidate(person_id, *, strict=False):
        assert strict is True
        invalidated.append(person_id)

    monkeypatch.setattr(main, "_require_person_owner", _allow)
    monkeypatch.setattr(main, "_finish_person_read", finish)
    monkeypatch.setattr(main, "_fetch_full_career_dna_profile", fetch)
    monkeypatch.setattr(profile_intelligence, "build", build)
    monkeypatch.setattr(cache, "get_profile_intelligence", no_cached)
    monkeypatch.setattr(cache, "set_profile_intelligence", store)
    monkeypatch.setattr(cache, "invalidate_person", invalidate)

    with pytest.raises(HTTPException) as error:
        await main.brain_profile_intelligence("person-1", request=object())

    assert error.value.status_code == 410
    assert invalidated == ["person-1"]


@pytest.mark.asyncio
async def test_brain_cache_invalidation_removes_profile_narrative(monkeypatch):
    deleted: list[str] = []

    class FakeRedis:
        async def delete(self, key):
            deleted.append(key)
            return 1

    monkeypatch.setattr(redis_cache, "_get_redis", lambda: FakeRedis())

    await redis_cache.invalidate_person("person-1")

    assert deleted == list(redis_cache.person_cache_keys("person-1"))
    assert redis_cache._key("profile_intelligence", pid="person-1") in deleted


@pytest.mark.asyncio
async def test_privacy_cache_compensation_propagates_delete_failure(monkeypatch):
    class FailingRedis:
        async def delete(self, _key):
            raise ConnectionError("redis delete failed")

    monkeypatch.setattr(redis_cache, "_get_redis", lambda: FailingRedis())

    with pytest.raises(ConnectionError, match="redis delete failed"):
        await redis_cache.invalidate_person("person-1", strict=True)


@pytest.mark.asyncio
async def test_profile_cache_write_holds_identity_guard_through_redis_set(
    monkeypatch,
):
    events: list[str] = []

    @asynccontextmanager
    async def guard(person_id, expected_epoch):
        assert person_id == "person-1"
        assert expected_epoch == 7
        events.append("guard-enter")
        yield
        events.append("guard-exit")

    class FakeRedis:
        async def setex(self, _key, _ttl, _value):
            events.append("redis-set")

    monkeypatch.setattr(privacy_erasure, "person_identity_guard", guard)
    monkeypatch.setattr(redis_cache, "_get_redis", lambda: FakeRedis())

    await redis_cache.set_profile_intelligence(
        "person-1",
        {"executive_summary": "Current identity"},
        expected_identity_epoch=7,
    )

    assert events == ["guard-enter", "redis-set", "guard-exit"]


@pytest.mark.asyncio
async def test_profile_cache_failed_set_is_strictly_compensated(monkeypatch):
    stored: dict[str, str] = {}

    @asynccontextmanager
    async def guard(_person_id, _expected_epoch):
        yield

    class FakeRedis:
        async def setex(self, key, _ttl, value):
            stored[key] = value
            raise ConnectionError("reply lost after write")

        async def eval(self, _script, _num_keys, key, expected):
            if stored.get(key) == expected:
                del stored[key]
                return 1
            return 0

    monkeypatch.setattr(privacy_erasure, "person_identity_guard", guard)
    monkeypatch.setattr(redis_cache, "_get_redis", lambda: FakeRedis())

    with pytest.raises(ConnectionError, match="reply lost after write"):
        await redis_cache.set_profile_intelligence(
            "person-1",
            {"executive_summary": "Private narrative"},
            expected_identity_epoch=3,
        )

    assert stored == {}


@pytest.mark.asyncio
async def test_profile_cache_rejects_delete_reactivate_aba(monkeypatch):
    invalidated: list[str] = []

    async def fetch(_person_id):
        return {"roles": [{"title": "Old Engineer"}]}

    async def get_cached(*_args, **_kwargs):
        return {"executive_summary": "Narrative from deleted identity"}

    async def current(_person_id):
        return 7

    async def require(_person_id, expected_epoch):
        assert expected_epoch == 7
        raise privacy_erasure.PersonIdentitySupersededError("advanced to 8")

    async def invalidate(person_id, *, strict=False):
        assert strict is True
        invalidated.append(person_id)

    monkeypatch.setattr(main, "_require_person_owner", _allow)
    monkeypatch.setattr(main, "_finish_person_read", _allow)
    monkeypatch.setattr(main, "_fetch_full_career_dna_profile", fetch)
    monkeypatch.setattr(cache, "get_profile_intelligence", get_cached)
    monkeypatch.setattr(cache, "invalidate_person", invalidate)
    monkeypatch.setattr(privacy_erasure, "person_identity_epoch", current)
    monkeypatch.setattr(privacy_erasure, "require_person_identity_epoch", require)

    with pytest.raises(HTTPException) as error:
        await main.brain_profile_intelligence("person-1", request=object())

    assert error.value.status_code == 410
    assert invalidated == ["person-1"]


@pytest.mark.asyncio
async def test_generated_profile_cache_rejects_delete_reactivate_aba(monkeypatch):
    invalidated: list[str] = []
    stored: list[dict] = []

    async def fetch(_person_id):
        return {"roles": [{"title": "Old Engineer"}]}

    async def no_cached(*_args, **_kwargs):
        return None

    async def build(_profile):
        return {
            "executive_summary": "Narrative from deleted identity",
            "recruiter_pitch": "",
            "leadership_summary": "",
        }

    async def store(_person_id, result, **_kwargs):
        stored.append(result)

    async def current(_person_id):
        return 7

    async def require(_person_id, expected_epoch):
        assert expected_epoch == 7
        raise privacy_erasure.PersonIdentitySupersededError("advanced to 8")

    async def invalidate(person_id, *, strict=False):
        assert strict is True
        invalidated.append(person_id)

    monkeypatch.setattr(main, "_require_person_owner", _allow)
    monkeypatch.setattr(main, "_finish_person_read", _allow)
    monkeypatch.setattr(main, "_fetch_full_career_dna_profile", fetch)
    monkeypatch.setattr(profile_intelligence, "build", build)
    monkeypatch.setattr(cache, "get_profile_intelligence", no_cached)
    monkeypatch.setattr(cache, "set_profile_intelligence", store)
    monkeypatch.setattr(cache, "invalidate_person", invalidate)
    monkeypatch.setattr(privacy_erasure, "person_identity_epoch", current)
    monkeypatch.setattr(privacy_erasure, "require_person_identity_epoch", require)

    with pytest.raises(HTTPException) as error:
        await main.brain_profile_intelligence("person-1", request=object())

    assert stored[0]["executive_summary"] == "Narrative from deleted identity"
    assert error.value.status_code == 410
    assert invalidated == ["person-1"]
