from __future__ import annotations

import asyncio
import fnmatch
import inspect
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
import uuid

import pytest


pytest.importorskip("apscheduler")

import asyncpg
import redis.asyncio as aioredis
from fastapi import HTTPException

import brain_api.main as brain_main
from brain_api.entitlements import usage as entitlement_usage
import career_dna_service.cache as career_cache
import career_dna_service.main as career_main
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from career_dna_service.graph import neo4j_client
from memory import semantic


class _MemoryRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}

    async def eval(self, script, _numkeys, *args):
        if "cjson.decode" in script:
            key, _ttl, payload, incoming_order, incoming_status, incoming_epoch = args
            current = json.loads(self.values[key]) if key in self.values else None
            if current is not None:
                current_epoch = current.get("identity_epoch")
                current_order = current.get("upload_order")
                if type(current_epoch) is not int:
                    current_epoch = 0
                if current_epoch > incoming_epoch:
                    return 0
                same_epoch = current_epoch == incoming_epoch
                if same_epoch and type(current_order) is int:
                    if current_order > incoming_order:
                        return 0
                    if (
                        current_order == incoming_order
                        and career_cache._resume_job_status_rank(
                            str(current.get("status") or "")
                        )
                        > career_cache._resume_job_status_rank(incoming_status)
                    ):
                        return 0
            self.values[key] = payload
            return 1
        erasure_key, cache_key, index_key, _ttl, payload, _index_ttl = args
        if erasure_key in self.values:
            return 0
        self.values[cache_key] = payload
        self.sets.setdefault(index_key, set()).add(cache_key)
        return 1

    async def get(self, key):
        return self.values.get(key)

    async def mget(self, *keys):
        return [self.values.get(key) for key in keys]

    async def set(self, key, value):
        self.values[key] = value
        return True

    async def setex(self, key, _ttl, value):
        self.values[key] = value
        return True

    async def sadd(self, key, value):
        self.sets.setdefault(key, set()).add(value)
        return 1

    async def srem(self, key, value):
        members = self.sets.get(key, set())
        existed = value in members
        members.discard(value)
        return int(existed)

    async def expire(self, _key, _ttl):
        return True

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def scan_iter(self, match, count=None):
        del count
        keys = set(self.values) | set(self.sets)
        for key in sorted(keys):
            if fnmatch.fnmatch(key, match):
                yield key

    async def delete(self, *keys):
        deleted = 0
        for key in keys:
            existed = key in self.values or key in self.sets
            self.values.pop(key, None)
            self.sets.pop(key, None)
            deleted += int(existed)
        return deleted


@pytest.mark.asyncio
async def test_usage_release_cannot_recreate_data_behind_erasure_barrier(monkeypatch):
    person_id = "person-being-reactivated"
    metric = "brain_requests_daily"
    idempotency_key = "request-1"
    replay_hash = entitlement_usage.hashlib.sha256(
        idempotency_key.encode()
    ).hexdigest()
    marker = entitlement_usage._erasure_key(person_id)
    usage_key, _ttl = entitlement_usage._key(person_id, metric)
    replay_key = entitlement_usage._usage_request_key(
        person_id,
        metric,
        replay_hash,
    )

    class Redis:
        def __init__(self):
            self.values = {marker: "1", replay_key: person_id, usage_key: 1}

        async def eval(self, _script, numkeys, *args):
            assert numkeys == 3
            erasure_key, supplied_replay_key, supplied_usage_key, amount = args
            if erasure_key in self.values:
                return -1
            if supplied_replay_key not in self.values:
                return 0
            self.values.pop(supplied_replay_key)
            remaining = int(self.values.get(supplied_usage_key, 0)) - int(amount)
            if remaining <= 0:
                self.values.pop(supplied_usage_key, None)
            else:
                self.values[supplied_usage_key] = remaining
            return 1

        async def aclose(self):
            return None

    redis = Redis()
    monkeypatch.setattr(entitlement_usage, "_metering_redis", lambda: redis)

    assert await entitlement_usage.release_consumption(
        person_id,
        metric,
        idempotency_key,
    ) is False
    assert redis.values == {marker: "1", replay_key: person_id, usage_key: 1}

    # Once reactivation intentionally lifts the marker, the same compensation
    # remains retryable and removes the reservation exactly once.
    redis.values.pop(marker)
    assert await entitlement_usage.release_consumption(
        person_id,
        metric,
        idempotency_key,
    ) is True
    assert replay_key not in redis.values
    assert usage_key not in redis.values


@pytest.mark.asyncio
async def test_person_erasure_invalidates_profile_and_every_skill_gap(monkeypatch):
    redis = _MemoryRedis()
    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)

    person_id = "person-to-erase"
    other_person_id = "person-to-keep"
    await career_cache.set_career_dna(person_id, {"person_id": person_id})
    await career_cache.set_skill_gap(person_id, "Staff Engineer", [{"skill": "systems"}])
    await career_cache.set_skill_gap(person_id, "Engineering Manager", [{"skill": "hiring"}])
    await career_cache.set_career_dna(other_person_id, {"person_id": other_person_id})
    await career_cache.set_skill_gap(other_person_id, "Staff Engineer", [{"skill": "scope"}])
    await career_cache.set_trajectory("Engineer", "Staff Engineer", "senior", 3, {"steps": []})

    legacy_key = career_cache._legacy_skill_gap_key(person_id, "Legacy Role")
    redis.values[legacy_key] = json.dumps([{"skill": "legacy"}])
    # Simulate an old/partially indexed entitlements write. Predictable
    # person-scoped keys must still be swept without trusting the index.
    unindexed_entitlements = career_cache._key("entitlements", pid=person_id)
    redis.values[unindexed_entitlements] = json.dumps({"features": {"old": True}})

    deleted = await career_cache.erase_person(person_id)

    assert deleted >= 5
    assert await career_cache.get_career_dna(person_id) is None
    assert await career_cache.get_skill_gap(person_id, "Staff Engineer") is None
    assert await career_cache.get_skill_gap(person_id, "Engineering Manager") is None
    assert legacy_key not in redis.values
    assert unindexed_entitlements not in redis.values
    assert redis.values[career_cache._person_erasure_key(person_id)] == "1"

    assert await career_cache.get_career_dna(other_person_id) == {
        "person_id": other_person_id
    }
    assert await career_cache.get_skill_gap(other_person_id, "Staff Engineer") == [
        {"skill": "scope"}
    ]
    assert await career_cache.get_trajectory(
        "Engineer", "Staff Engineer", "senior", 3
    ) == {"steps": []}

    await career_cache.set_career_dna(person_id, {"person_id": person_id})
    await career_cache.set_skill_gap(person_id, "New Role", [{"skill": "new"}])
    assert await career_cache.get_career_dna(person_id) is None
    assert await career_cache.get_skill_gap(person_id, "New Role") is None


@pytest.mark.asyncio
async def test_person_reactivation_starts_with_empty_unblocked_cache(monkeypatch):
    redis = _MemoryRedis()
    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)
    person_id = "returning-person"
    profile_key = career_cache._key("career_dna", pid=person_id)
    job_key = career_cache._resume_job_key(person_id)
    marker_key = career_cache._person_erasure_key(person_id)
    redis.values.update({
        profile_key: json.dumps({"person_id": person_id, "old": True}),
        job_key: json.dumps({"status": "complete", "old": True}),
        marker_key: "1",
    })

    await career_cache.reactivate_person(person_id)

    assert marker_key not in redis.values
    assert profile_key not in redis.values
    assert job_key not in redis.values
    await career_cache.set_career_dna(person_id, {"person_id": person_id})
    assert await career_cache.get_career_dna(person_id) == {
        "person_id": person_id
    }


@pytest.mark.asyncio
async def test_person_cache_writes_reject_delete_reactivate_aba(monkeypatch):
    redis = _MemoryRedis()

    @asynccontextmanager
    async def stale_identity_guard(
        _person_id,
        *,
        expected_identity_epoch=None,
    ):
        assert expected_identity_epoch == 5
        raise semantic.PersonIdentitySupersededError("identity advanced to 6")
        yield  # pragma: no cover

    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)
    monkeypatch.setattr(semantic, "person_ingestion_guard", stale_identity_guard)

    with pytest.raises(semantic.PersonIdentitySupersededError):
        await career_cache.set_career_dna(
            "person-1",
            {"person_id": "person-1", "generation": "old"},
            identity_epoch=5,
        )
    with pytest.raises(semantic.PersonIdentitySupersededError):
        await career_cache.set_skill_gap(
            "person-1",
            "Staff Engineer",
            [{"skill": "old"}],
            identity_epoch=5,
        )
    with pytest.raises(semantic.PersonIdentitySupersededError):
        await career_cache.set_entitlements(
            "person-1",
            {"features": {"old": True}},
            identity_epoch=5,
        )

    assert career_cache._key("career_dna", pid="person-1") not in redis.values
    assert (
        career_cache._skill_gap_key("person-1", "Staff Engineer")
        not in redis.values
    )
    assert career_cache._key("entitlements", pid="person-1") not in redis.values


@pytest.mark.asyncio
async def test_person_cache_compensation_failure_is_not_swallowed(monkeypatch):
    class CompensationFailureRedis(_MemoryRedis):
        async def sadd(self, _key, _value):
            raise ConnectionError("index unavailable")

        async def delete(self, *_keys):
            raise ConnectionError("compensating delete unavailable")

    redis = CompensationFailureRedis()
    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)

    with pytest.raises(
        career_cache.PersonCachePrivacyError,
        match="privacy compensation failed",
    ):
        await career_cache.set_career_dna(
            "person-1",
            {"person_id": "person-1", "private": True},
        )


@pytest.mark.asyncio
async def test_person_cache_indeterminate_post_check_removes_value(monkeypatch):
    class PostCheckFailureRedis(_MemoryRedis):
        def __init__(self):
            super().__init__()
            self.get_calls = 0

        async def get(self, key):
            self.get_calls += 1
            if self.get_calls == 2:
                raise ConnectionError("erasure marker read unavailable")
            return await super().get(key)

    redis = PostCheckFailureRedis()
    person_id = "person-1"
    cache_key = career_cache._key("career_dna", pid=person_id)
    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)

    with pytest.raises(
        career_cache.PersonCachePrivacyError,
        match="post-write privacy check failed",
    ):
        await career_cache.set_career_dna(
            person_id,
            {"person_id": person_id, "private": True},
        )

    assert cache_key not in redis.values
    assert cache_key not in redis.sets.get(
        career_cache._person_key_index(person_id),
        set(),
    )


@pytest.mark.asyncio
async def test_resume_job_rejects_a_pre_delete_identity_epoch(monkeypatch):
    redis = _MemoryRedis()
    current_epoch = 3

    @asynccontextmanager
    async def guard(_person_id, *, expected_identity_epoch=None):
        if expected_identity_epoch != current_epoch:
            raise semantic.PersonIdentitySupersededError("stale identity epoch")
        yield current_epoch

    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)
    monkeypatch.setattr(semantic, "person_ingestion_guard", guard)

    with pytest.raises(semantic.PersonIdentitySupersededError):
        await career_cache.set_resume_job("person-1", {
            "status": "error",
            "upload_order": 1,
            "identity_epoch": 2,
        })

    assert career_cache._resume_job_key("person-1") not in redis.values


@pytest.mark.asyncio
async def test_older_resume_failure_cannot_clobber_newer_success(monkeypatch):
    redis = _MemoryRedis()

    @asynccontextmanager
    async def guard(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 4
        yield 4

    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)
    monkeypatch.setattr(semantic, "person_ingestion_guard", guard)

    assert await career_cache.set_resume_job("person-1", {
        "status": "ok",
        "upload_order": 2,
        "identity_epoch": 4,
        "filename": "new.pdf",
    }) is True
    assert await career_cache.set_resume_job("person-1", {
        "status": "error",
        "upload_order": 1,
        "identity_epoch": 4,
        "filename": "old.pdf",
    }) is False

    stored = json.loads(redis.values[career_cache._resume_job_key("person-1")])
    assert stored["status"] == "ok"
    assert stored["filename"] == "new.pdf"


@pytest.mark.asyncio
async def test_resume_job_compares_identity_epoch_before_upload_order(monkeypatch):
    redis = _MemoryRedis()
    key = career_cache._resume_job_key("person-1")
    redis.values[key] = json.dumps({
        "status": "ok",
        "upload_order": 99,
        "identity_epoch": 3,
        "filename": "deleted-identity.pdf",
    })

    @asynccontextmanager
    async def guard(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 4
        yield 4

    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)
    monkeypatch.setattr(semantic, "person_ingestion_guard", guard)

    assert await career_cache.set_resume_job("person-1", {
        "status": "processing",
        "upload_order": 1,
        "identity_epoch": 4,
        "filename": "fresh-identity.pdf",
    }) is True

    stored = json.loads(redis.values[key])
    assert stored["identity_epoch"] == 4
    assert stored["upload_order"] == 1
    assert stored["filename"] == "fresh-identity.pdf"


@pytest.mark.asyncio
async def test_delete_surfaces_strict_cache_failure(monkeypatch):
    async def run_write(query, _params):
        assert query == career_main._TOMBSTONE_PERSON_QUERY
        return []

    async def run_write_batch(_statements):
        return []

    async def fail_cache(_person_id):
        raise ConnectionError("redis unavailable")

    async def purge_postgres(_person_id):
        return ["public.episodic_memory"]

    monkeypatch.setattr(neo4j_client, "run_write", run_write)
    monkeypatch.setattr(neo4j_client, "run_write_batch", run_write_batch)
    monkeypatch.setattr(career_cache, "erase_person", fail_cache)
    monkeypatch.setattr(career_main, "_purge_postgres_person_data", purge_postgres)

    with pytest.raises(HTTPException) as error:
        await career_main.tombstone_person("cache-failure-person")

    assert error.value.status_code == 503
    assert error.value.detail["status"] == "partial"
    assert error.value.detail["persistence"]["profile_cache"] == "failed"
    assert error.value.detail["persistence"]["neo4j_identity"] == "retained"
    assert {"component": "profile_cache", "error_type": "ConnectionError"} in (
        error.value.detail["errors"]
    )


@pytest.mark.asyncio
async def test_delete_continues_graph_cleanup_when_session_store_is_down(monkeypatch):
    from career_dna_service.ingestion import discovery_pipeline

    graph_cleaned = False

    async def run_write(_query, _params):
        return []

    async def run_write_batch(_statements):
        nonlocal graph_cleaned
        graph_cleaned = True
        return []

    async def noop(*_args):
        return []

    async def fail_sessions(_person_id):
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(neo4j_client, "run_write", run_write)
    monkeypatch.setattr(neo4j_client, "run_write_batch", run_write_batch)
    monkeypatch.setattr(career_cache, "erase_person", noop)
    monkeypatch.setattr(career_main, "_purge_postgres_person_data", noop)
    monkeypatch.setattr(discovery_pipeline, "erase_person_sessions", fail_sessions)

    with pytest.raises(HTTPException) as error:
        await career_main.tombstone_person("session-store-failure-person")

    assert graph_cleaned is True
    assert error.value.detail["persistence"]["discovery_sessions"] == "failed"
    assert error.value.detail["persistence"]["neo4j_person_data"] == "complete"
    assert {
        "component": "discovery_sessions",
        "error_type": "ConnectionError",
    } in error.value.detail["errors"]


class _CoordinatedTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        if self.connection.held_lock is not None:
            self.connection.held_lock.release()
            self.connection.held_lock = None


class _CoordinatedPostgres:
    def __init__(self):
        self.locks: dict[int, asyncio.Lock] = {}
        self.markers: set[str] = set()
        self.identity_epochs: dict[str, int] = {}
        self.episodic_people: list[str] = []
        self.connection_count = 0
        self.pauses: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}

    def pause_task(self, task_name: str) -> tuple[asyncio.Event, asyncio.Event]:
        entered = asyncio.Event()
        release = asyncio.Event()
        self.pauses[task_name] = (entered, release)
        return entered, release

    async def connect(self, _dsn):
        self.connection_count += 1
        return _CoordinatedConnection(self)


class _CoordinatedConnection:
    def __init__(self, store: _CoordinatedPostgres):
        self.store = store
        self.held_lock: asyncio.Lock | None = None

    def transaction(self):
        return _CoordinatedTransaction(self)

    async def execute(self, sql, *args):
        normalized = " ".join(sql.split())
        if "CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones" in normalized:
            return "CREATE TABLE"
        if "CREATE TABLE IF NOT EXISTS privacy_identity_epochs" in normalized:
            return "CREATE TABLE"
        if "pg_advisory_xact_lock" in normalized:
            lock = self.store.locks.setdefault(args[0], asyncio.Lock())
            await lock.acquire()
            self.held_lock = lock
            task = asyncio.current_task()
            pause = self.store.pauses.get(task.get_name() if task else "")
            if pause is not None:
                entered, release = pause
                entered.set()
                await release.wait()
            return "SELECT 1"
        if "INSERT INTO privacy_erasure_tombstones" in normalized:
            self.store.markers.add(args[0])
            return "INSERT 0 1"
        if "INSERT INTO privacy_identity_epochs" in normalized:
            person_hash = args[0]
            self.store.identity_epochs[person_hash] = (
                self.store.identity_epochs.get(person_hash, 0) + 1
            )
            return "INSERT 0 1"
        if "INSERT INTO episodic_memory" in normalized:
            person_id = args[1]
            person_hash = args[5]
            if person_hash in self.store.markers:
                return "INSERT 0 0"
            self.store.episodic_people.append(person_id)
            return "INSERT 0 1"
        if normalized.startswith("DELETE FROM"):
            person_id = args[0]
            self.store.episodic_people = [
                value for value in self.store.episodic_people if value != person_id
            ]
            return "DELETE"
        raise AssertionError(f"Unexpected SQL: {normalized}")

    async def fetch(self, sql):
        assert "information_schema.columns" in sql
        return [{"table_schema": "public", "table_name": "episodic_memory"}]

    async def fetchval(self, sql, *_args):
        assert "current_schema()" in sql
        return "public"

    async def close(self):
        return None


async def _write_test_turn(person_id: str) -> bool:
    return await brain_main._write_episodic_turn(
        session_id=f"session-{person_id}",
        person_id=person_id,
        turn_type="invoke_complete",
        content={"private": True},
        trace_id=f"trace-{person_id}",
    )


@pytest.mark.asyncio
async def test_each_deletion_retry_advances_the_operation_watermark(monkeypatch):
    postgres = _CoordinatedPostgres()
    person_id = "retried-erasure-person"
    person_hash = career_main._person_erasure_hash(person_id)
    monkeypatch.setattr(asyncpg, "connect", postgres.connect)
    monkeypatch.setattr(career_main, "_asyncpg_dsn", lambda: "postgresql://test")

    await career_main._purge_postgres_person_data(person_id)
    await career_main._purge_postgres_person_data(person_id)

    assert postgres.identity_epochs[person_hash] == 2


@pytest.mark.asyncio
async def test_background_compatibility_shim_does_not_schedule_a_task(monkeypatch):
    postgres = _CoordinatedPostgres()
    monkeypatch.setattr(asyncpg, "connect", postgres.connect)
    monkeypatch.setattr(brain_main, "_asyncpg_dsn", lambda: "postgresql://test")

    pending = brain_main._write_episodic_turn_bg(
        session_id="session-1",
        person_id="person-1",
        turn_type="invoke_start",
        content={"request_type": "career_map"},
        trace_id="trace-1",
    )

    assert inspect.isawaitable(pending)
    assert postgres.connection_count == 0
    assert await pending is True
    assert postgres.connection_count == 1


@pytest.mark.asyncio
async def test_memory_write_and_erasure_are_serialized_in_both_orders(monkeypatch):
    postgres = _CoordinatedPostgres()
    monkeypatch.setattr(asyncpg, "connect", postgres.connect)
    monkeypatch.setattr(brain_main, "_asyncpg_dsn", lambda: "postgresql://test")
    monkeypatch.setattr(career_main, "_asyncpg_dsn", lambda: "postgresql://test")

    writer_first = "writer-first-person"
    writer_entered, release_writer = postgres.pause_task("writer-first")
    writer = asyncio.create_task(
        _write_test_turn(writer_first),
        name="writer-first",
    )
    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    eraser = asyncio.create_task(
        career_main._purge_postgres_person_data(writer_first),
        name="eraser-second",
    )
    await asyncio.sleep(0)
    release_writer.set()

    assert await writer is True
    assert await eraser == ["public.episodic_memory"]
    assert writer_first not in postgres.episodic_people
    assert career_main._person_erasure_hash(writer_first) in postgres.markers

    eraser_first = "eraser-first-person"
    eraser_entered, release_eraser = postgres.pause_task("eraser-first")
    eraser = asyncio.create_task(
        career_main._purge_postgres_person_data(eraser_first),
        name="eraser-first",
    )
    await asyncio.wait_for(eraser_entered.wait(), timeout=1)
    writer = asyncio.create_task(
        _write_test_turn(eraser_first),
        name="writer-second",
    )
    await asyncio.sleep(0)
    release_eraser.set()

    assert await eraser == ["public.episodic_memory"]
    assert await writer is False
    assert eraser_first not in postgres.episodic_people

    assert career_main._person_erasure_hash(eraser_first) == (
        brain_main._person_erasure_hash(eraser_first)
    )
    assert career_main._person_erasure_lock_id(eraser_first) == (
        brain_main._person_erasure_lock_id(eraser_first)
    )


def test_semantic_ingestion_locks_before_durable_tombstone_check():
    upsert = " ".join(semantic._UPSERT_FACT_SQL.split())
    semantic_lock = " ".join(semantic._SEMANTIC_ERASURE_LOCK_SQL.split())
    replacement = " ".join(semantic._REPLACE_SOURCE_SQL.split())
    deletion_lock = " ".join(career_main._ACQUIRE_PERSON_ERASURE_LOCKS_SQL.split())

    assert "pg_advisory_xact_lock" in semantic_lock
    assert "privacy-erasure-semantic:" in semantic_lock
    assert "privacy_erasure_tombstones" in upsert
    assert "subject_id_hash = $7" in upsert
    assert replacement.index("pg_advisory_xact_lock") < replacement.index(
        "DELETE FROM semantic_memory"
    )
    assert "privacy-erasure-semantic:" in deletion_lock
    assert semantic.person_erasure_lock_id("same-person") == (
        career_main._person_erasure_lock_id("same-person")
    )
    assert semantic.person_erasure_hash("same-person") == (
        career_main._person_erasure_hash("same-person")
    )


class _ResumeErasureBarrier:
    def __init__(self):
        self.locks: dict[str, asyncio.Lock] = {}
        self.markers: set[str] = set()
        self.pauses: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.events: list[tuple[str, str]] = []

    def pause_task(self, task_name: str) -> tuple[asyncio.Event, asyncio.Event]:
        entered = asyncio.Event()
        release = asyncio.Event()
        self.pauses[task_name] = (entered, release)
        return entered, release

    async def _pause(self) -> None:
        task = asyncio.current_task()
        pause = self.pauses.pop(task.get_name() if task else "", None)
        if pause is not None:
            entered, release = pause
            entered.set()
            await release.wait()

    @asynccontextmanager
    async def guard(self, person_id: str):
        async with self.locks.setdefault(person_id, asyncio.Lock()):
            await self._pause()
            if person_id in self.markers:
                raise semantic.PersonErasedError("durably erased")
            yield

    async def erase(self, person_id: str) -> list[str]:
        async with self.locks.setdefault(person_id, asyncio.Lock()):
            await self._pause()
            self.markers.add(person_id)
            self.events.append(("durable_marker", person_id))
        return ["public.semantic_memory"]


@pytest.mark.asyncio
async def test_resume_commit_and_erasure_are_serialized_in_both_orders(monkeypatch):
    barrier = _ResumeErasureBarrier()
    graph_present: set[str] = set()

    async def resume_query(*args, **kwargs):
        return []

    async def resume_batch(statements):
        for query, params in statements:
            if query == "RESUME_WRITE":
                graph_present.add(params["person_id"])

    async def no_memory_sync(*args, **kwargs):
        return None

    async def graph_write(query, params):
        barrier.events.append(("neo4j_tombstone", params["person_id"]))
        graph_present.discard(params["person_id"])
        return []

    async def graph_cleanup(statements):
        person_id = statements[0][1]["person_id"]
        graph_present.discard(person_id)
        return []

    async def erase_cache(_person_id):
        return 0

    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_ingestion_guard",
        barrier.guard,
    )
    monkeypatch.setattr(resume_pipeline, "run_query", resume_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", resume_batch)
    monkeypatch.setattr(resume_pipeline, "_sync_resume_memory", no_memory_sync)
    monkeypatch.setattr(career_main, "_purge_postgres_person_data", barrier.erase)
    monkeypatch.setattr(neo4j_client, "run_write", graph_write)
    monkeypatch.setattr(neo4j_client, "run_write_batch", graph_cleanup)
    monkeypatch.setattr(career_cache, "erase_person", erase_cache)

    async def commit(person_id: str):
        return await resume_pipeline._commit_resume_snapshot(
            person_id=person_id,
            source_id=f"source-{person_id}",
            extraction={},
            graph_statements=[("RESUME_WRITE", {"person_id": person_id})],
        )

    writer_first = "resume-writer-first"
    writer_entered, release_writer = barrier.pause_task("resume-writer-first")
    writer = asyncio.create_task(commit(writer_first), name="resume-writer-first")
    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    eraser = asyncio.create_task(
        career_main.tombstone_person(writer_first),
        name="resume-eraser-second",
    )
    await asyncio.sleep(0)
    assert not eraser.done()
    release_writer.set()
    assert (await writer)[0] == "ok"
    assert (await eraser)["status"] == "deleted"
    assert writer_first not in graph_present

    eraser_first = "resume-eraser-first"
    eraser_entered, release_eraser = barrier.pause_task("resume-eraser-first")
    eraser = asyncio.create_task(
        career_main.tombstone_person(eraser_first),
        name="resume-eraser-first",
    )
    await asyncio.wait_for(eraser_entered.wait(), timeout=1)
    writer = asyncio.create_task(commit(eraser_first), name="resume-writer-second")
    await asyncio.sleep(0)
    assert not writer.done()
    release_eraser.set()
    assert (await eraser)["status"] == "deleted"
    with pytest.raises(semantic.PersonErasedError):
        await writer
    assert eraser_first not in graph_present

    for person_id in (writer_first, eraser_first):
        person_events = [event for event, pid in barrier.events if pid == person_id]
        assert person_events.index("durable_marker") < person_events.index(
            "neo4j_tombstone"
        )


@pytest.mark.asyncio
async def test_delayed_resume_cannot_commit_after_delete_and_reactivation(monkeypatch):
    graph_written = False

    @asynccontextmanager
    async def current_identity_guard(
        _person_id,
        *,
        expected_identity_epoch=None,
    ):
        assert expected_identity_epoch == 1
        raise semantic.PersonIdentitySupersededError("identity advanced to 2")
        yield  # pragma: no cover

    async def graph_write(_statements):
        nonlocal graph_written
        graph_written = True

    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_ingestion_guard",
        current_identity_guard,
    )
    monkeypatch.setattr(resume_pipeline, "run_write_batch", graph_write)

    with pytest.raises(semantic.PersonIdentitySupersededError):
        await resume_pipeline._commit_resume_snapshot(
            person_id="reactivated-person",
            source_id="old-source",
            extraction={},
            graph_statements=[("OLD_RESUME_WRITE", {})],
            expected_identity_epoch=1,
        )

    assert graph_written is False


def _setting(name: str, default: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.split(" #", 1)[0].strip() or default
    return default


@pytest.mark.asyncio
async def test_live_redis_person_erasure_invalidates_all_current_keys(monkeypatch):
    if os.environ.get("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("Set RUN_REDIS_INTEGRATION=1 to run live Redis erasure tests")

    redis_url = _setting("REDIS_URL", "redis://127.0.0.1:6379/0")
    redis_url = redis_url.replace("redis://redis:6379", "redis://127.0.0.1:6379")
    client = aioredis.from_url(redis_url, decode_responses=True)
    suffix = uuid.uuid4().hex
    person_id = f"cache-erasure-{suffix}"
    other_person_id = f"cache-retained-{suffix}"
    monkeypatch.setattr(career_cache, "_pool", client)
    reachable = False

    try:
        try:
            await client.ping()
            reachable = True
        except Exception as exc:
            pytest.skip(f"Live Redis is not reachable: {exc}")

        await career_cache.set_career_dna(person_id, {"person_id": person_id})
        await career_cache.set_skill_gap(person_id, "Role A", [{"skill": "a"}])
        await career_cache.set_skill_gap(person_id, "Role B", [{"skill": "b"}])
        await career_cache.set_skill_gap(other_person_id, "Role A", [{"skill": "keep"}])

        await career_cache.erase_person(person_id)

        assert await career_cache.get_career_dna(person_id) is None
        assert await career_cache.get_skill_gap(person_id, "Role A") is None
        assert await career_cache.get_skill_gap(person_id, "Role B") is None
        assert await career_cache.get_skill_gap(other_person_id, "Role A") == [
            {"skill": "keep"}
        ]
        assert await client.exists(career_cache._person_erasure_key(person_id)) == 1
    finally:
        if reachable:
            cleanup_keys = {
                career_cache._person_erasure_key(person_id),
                career_cache._person_key_index(person_id),
                career_cache._key("career_dna", pid=person_id),
                career_cache._person_erasure_key(other_person_id),
                career_cache._person_key_index(other_person_id),
                career_cache._key("career_dna", pid=other_person_id),
            }
            for scoped_id in (person_id, other_person_id):
                async for key in client.scan_iter(
                    match=f"brain:skill_gap:{career_cache._person_token(scoped_id)}:*"
                ):
                    cleanup_keys.add(key)
            await client.delete(*cleanup_keys)
        await client.aclose()
        monkeypatch.setattr(career_cache, "_pool", None)


class _LiveConnectionProxy:
    def __init__(self, connection, lock_requested: dict[str, asyncio.Event]):
        self.connection = connection
        self.lock_requested = lock_requested

    def transaction(self):
        return self.connection.transaction()

    async def execute(self, sql, *args):
        if "pg_advisory_xact_lock" in sql:
            task = asyncio.current_task()
            event = self.lock_requested.get(task.get_name() if task else "")
            if event is not None:
                event.set()
        return await self.connection.execute(sql, *args)

    async def fetch(self, sql, *args):
        return await self.connection.fetch(sql, *args)

    async def fetchval(self, sql, *args):
        return await self.connection.fetchval(sql, *args)

    async def close(self):
        await self.connection.close()


@pytest.mark.asyncio
async def test_live_postgres_reactivation_migration_blocks_legacy_delete():
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip(
            "Set RUN_POSTGRES_INTEGRATION=1 to run live PostgreSQL erasure tests"
        )

    dsn = (
        f"postgresql://{_setting('POSTGRES_USER', 'brain')}:"
        f"{_setting('POSTGRES_PASSWORD', 'brainsecret')}@127.0.0.1:"
        f"{_setting('POSTGRES_HOST_PORT', '5435')}/"
        f"{_setting('POSTGRES_DB', 'brain')}"
    )
    migration = (
        Path(__file__).resolve().parents[1]
        / "infra"
        / "postgres"
        / "migrations"
        / "017_privacy_identity_epochs.sql"
    ).read_text(encoding="utf-8")
    schema_name = f"privacy_epoch_test_{uuid.uuid4().hex}"

    connection = None
    schema_created = False
    try:
        try:
            connection = await asyncpg.connect(dsn)
        except Exception as exc:
            pytest.skip(f"Live PostgreSQL is not reachable: {exc}")

        await connection.execute(f"CREATE SCHEMA {schema_name}")
        schema_created = True
        await connection.execute(f"SET search_path TO {schema_name}, public")
        await connection.execute(career_main._CREATE_ERASURE_TOMBSTONES_SQL)
        await connection.execute(
            """
            CREATE TABLE auth_accounts (
                person_id TEXT PRIMARY KEY,
                deactivated_at TIMESTAMPTZ
            )
            """
        )
        await connection.execute(
            """
            INSERT INTO auth_accounts (person_id, deactivated_at)
            VALUES ('legacy-deactivated', now()), ('still-active', NULL)
            """
        )
        await connection.execute(migration)

        legacy_hash = career_main._person_erasure_hash("legacy-deactivated")
        active_hash = career_main._person_erasure_hash("still-active")
        assert await connection.fetchval(
            """
            SELECT identity_epoch
              FROM privacy_identity_epochs
             WHERE subject_id_hash = $1
            """,
            legacy_hash,
        ) == 1
        assert await connection.fetchval(
            """
            SELECT identity_epoch
              FROM privacy_identity_epochs
             WHERE subject_id_hash = $1
            """,
            active_hash,
        ) is None

        person_hash = "legacy-worker-tombstone"
        await connection.execute(
            "INSERT INTO privacy_erasure_tombstones (subject_id_hash) VALUES ($1)",
            person_hash,
        )

        with pytest.raises(
            asyncpg.PostgresError,
            match="privacy tombstone removal requires identity-epoch-v1 protocol",
        ):
            await connection.execute(
                "DELETE FROM privacy_erasure_tombstones WHERE subject_id_hash = $1",
                person_hash,
            )
        assert await connection.fetchval(
            "SELECT count(*) FROM privacy_erasure_tombstones "
            "WHERE subject_id_hash = $1",
            person_hash,
        ) == 1

        async with connection.transaction():
            await connection.execute(
                "SELECT set_config("
                "'starity.privacy_reactivation_protocol', $1, true)",
                career_main._PRIVACY_REACTIVATION_PROTOCOL,
            )
            await connection.execute(
                "DELETE FROM privacy_erasure_tombstones WHERE subject_id_hash = $1",
                person_hash,
            )
        assert await connection.fetchval(
            "SELECT count(*) FROM privacy_erasure_tombstones "
            "WHERE subject_id_hash = $1",
            person_hash,
        ) == 0
    finally:
        if connection is not None:
            if schema_created:
                await connection.execute("RESET search_path")
                await connection.execute(f"DROP SCHEMA {schema_name} CASCADE")
            await connection.close()


@pytest.mark.asyncio
async def test_live_postgres_inflight_memory_write_is_purged_and_future_write_blocked(
    monkeypatch,
):
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip(
            "Set RUN_POSTGRES_INTEGRATION=1 to run live PostgreSQL erasure tests"
        )

    dsn = (
        f"postgresql://{_setting('POSTGRES_USER', 'brain')}:"
        f"{_setting('POSTGRES_PASSWORD', 'brainsecret')}@127.0.0.1:"
        f"{_setting('POSTGRES_HOST_PORT', '5435')}/"
        f"{_setting('POSTGRES_DB', 'brain')}"
    )
    person_id = f"memory-erasure-{uuid.uuid4().hex}"
    person_hash = career_main._person_erasure_hash(person_id)
    lock_id = career_main._person_erasure_lock_id(person_id)
    original_connect = asyncpg.connect
    admin = None
    blocker = None
    try:
        admin = await original_connect(dsn)
        blocker = await original_connect(dsn)
    except Exception as exc:
        if admin is not None:
            await admin.close()
        pytest.skip(f"Live PostgreSQL is not reachable: {exc}")
    lock_requested = {
        "live-writer-first": asyncio.Event(),
        "live-eraser-second": asyncio.Event(),
    }

    async def proxied_connect(connect_dsn):
        connection = await original_connect(connect_dsn)
        return _LiveConnectionProxy(connection, lock_requested)

    monkeypatch.setattr(career_main, "_asyncpg_dsn", lambda: dsn)
    monkeypatch.setattr(brain_main, "_asyncpg_dsn", lambda: dsn)

    lock_released = False
    lock_acquired = False
    erasure_table_ready = False
    episodic_table_ready = False
    try:
        try:
            if await admin.fetchval("SELECT to_regclass('public.episodic_memory')") is None:
                pytest.skip("Live PostgreSQL does not have episodic_memory initialized")
            episodic_table_ready = True
            await admin.execute(career_main._CREATE_ERASURE_TOMBSTONES_SQL)
            erasure_table_ready = True
            await admin.execute(
                "DELETE FROM privacy_erasure_tombstones WHERE subject_id_hash = $1",
                person_hash,
            )
            await admin.execute(
                "DELETE FROM episodic_memory WHERE person_id = $1",
                person_id,
            )
            await blocker.execute("SELECT pg_advisory_lock($1)", lock_id)
            lock_acquired = True
        except Exception as exc:
            pytest.skip(f"Live PostgreSQL is not reachable or initialized: {exc}")

        monkeypatch.setattr(asyncpg, "connect", proxied_connect)
        writer = asyncio.create_task(
            _write_test_turn(person_id),
            name="live-writer-first",
        )
        await asyncio.wait_for(lock_requested["live-writer-first"].wait(), timeout=5)
        eraser = asyncio.create_task(
            career_main._purge_postgres_person_data(person_id),
            name="live-eraser-second",
        )
        await asyncio.wait_for(lock_requested["live-eraser-second"].wait(), timeout=5)

        await blocker.execute("SELECT pg_advisory_unlock($1)", lock_id)
        lock_released = True

        assert await asyncio.wait_for(writer, timeout=10) is True
        await asyncio.wait_for(eraser, timeout=10)
        assert await admin.fetchval(
            "SELECT count(*) FROM episodic_memory WHERE person_id = $1",
            person_id,
        ) == 0
        assert await _write_test_turn(person_id) is False
        assert await admin.fetchval(
            "SELECT count(*) FROM episodic_memory WHERE person_id = $1",
            person_id,
        ) == 0
    finally:
        if lock_acquired and not lock_released:
            await blocker.execute("SELECT pg_advisory_unlock($1)", lock_id)
        if episodic_table_ready:
            await admin.execute(
                "DELETE FROM episodic_memory WHERE person_id = $1",
                person_id,
            )
        if erasure_table_ready:
            await admin.execute(
                "DELETE FROM privacy_erasure_tombstones WHERE subject_id_hash = $1",
                person_hash,
            )
        await blocker.close()
        await admin.close()
