from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest

from career_dna_service import cache
from memory import semantic


class _FallbackRedis:
    """Small store that deliberately omits ``eval`` to exercise Python parity."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.now_seconds = 1_789_000_000
        self.now_microseconds = 123_456
        self.setex_calls: list[tuple[str, int, str]] = []

    async def time(self):
        return self.now_seconds, self.now_microseconds

    async def get(self, key: str):
        return self.values.get(key)

    async def setex(self, key: str, ttl: int, value: str):
        self.values[key] = value
        self.setex_calls.append((key, ttl, value))
        return True

    async def delete(self, key: str):
        return int(self.values.pop(key, None) is not None)


def _install_store(monkeypatch) -> _FallbackRedis:
    store = _FallbackRedis()

    @asynccontextmanager
    async def guard(_person_id: str, *, expected_identity_epoch=None):
        yield expected_identity_epoch

    monkeypatch.setattr(cache, "_get_redis", lambda: store)
    monkeypatch.setattr(semantic, "person_ingestion_guard", guard)
    return store


def _candidate(*, order: int, fingerprint: str = "fingerprint-1") -> dict:
    return {
        "filename": "resume.pdf",
        "format": "pdf",
        "upload_order": order,
        "identity_epoch": 4,
        "resume_fingerprint": fingerprint,
        "started_at": "2026-09-10T00:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_resume_job_claim_starts_newer_once_and_rejects_older(monkeypatch):
    store = _install_store(monkeypatch)

    untrusted = {
        **_candidate(order=1),
        "attempt": 99,
        "claim_id": "caller-controlled",
        "claim_started_at_us": 1,
        "processing_lease_expires_at": 1,
    }
    first = await cache.claim_resume_job("person-1", untrusted)
    replay = await cache.claim_resume_job("person-1", _candidate(order=1))
    newer = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2, fingerprint="fingerprint-2"),
    )
    older = await cache.claim_resume_job("person-1", _candidate(order=1))

    assert first["action"] == "start"
    assert first["job"]["attempt"] == 1
    assert len(first["job"]["claim_id"]) == 64
    assert first["job"]["claim_id"] != "caller-controlled"
    assert first["job"]["claim_started_at_us"] == (
        store.now_seconds * 1_000_000 + store.now_microseconds
    )
    assert first["job"]["processing_lease_expires_at"] == (
        store.now_seconds + cache._RESUME_PROCESSING_LEASE_SECONDS
    )
    assert replay["action"] == "existing"
    assert replay["job"] == first["job"]
    assert newer["action"] == "start"
    assert newer["job"]["attempt"] == 1
    assert newer["job"]["claim_id"] != first["job"]["claim_id"]
    assert newer["job"]["claim_started_at_us"] > first["job"]["claim_started_at_us"]
    assert older["action"] == "rejected"
    assert older["reason"] == "older_upload"


@pytest.mark.asyncio
async def test_newer_reservation_with_same_fingerprint_coalesces(monkeypatch):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))

    duplicate = await cache.claim_resume_job("person-1", _candidate(order=2))

    assert duplicate["action"] == "existing"
    assert duplicate["reason"] == "same_resume_coalesced"
    assert duplicate["job"] == first["job"]
    assert duplicate["job"]["upload_order"] == 1
    stored = json.loads(store.values[cache._resume_job_key("person-1")])
    assert stored == first["job"]


@pytest.mark.asyncio
async def test_newer_duplicate_retries_retryable_job_on_canonical_order(monkeypatch):
    _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    failed = {**first["job"], "status": "error", "retryable": True}
    assert await cache.set_resume_job("person-1", failed) is True

    retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2),
        retry=True,
    )

    assert retry["action"] == "start"
    assert retry["reason"] == "retry"
    assert retry["job"]["upload_order"] == first["job"]["upload_order"] == 1
    assert retry["job"]["attempt"] == 2
    assert retry["job"]["claim_id"] != first["job"]["claim_id"]
    assert retry["job"]["claim_started_at_us"] > first["job"]["claim_started_at_us"]


@pytest.mark.asyncio
async def test_explicit_retry_does_not_reopen_fresh_processing_work(monkeypatch):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    store.now_seconds += cache._RESUME_PROCESSING_LEASE_SECONDS - 1

    retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )

    assert retry["action"] == "existing"
    assert retry["reason"] == "already_admitted"
    assert retry["job"] == first["job"]


@pytest.mark.asyncio
async def test_explicit_retry_reclaims_processing_at_lease_deadline(monkeypatch):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    store.now_seconds += cache._RESUME_PROCESSING_LEASE_SECONDS

    passive_replay = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2),
    )
    retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2),
        retry=True,
    )
    duplicate_retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2),
        retry=True,
    )

    assert passive_replay["action"] == "existing"
    assert passive_replay["reason"] == "same_resume_coalesced"
    assert passive_replay["job"] == first["job"]
    assert retry["action"] == "start"
    assert retry["reason"] == "stale_processing_retry"
    assert retry["job"]["attempt"] == first["job"]["attempt"] + 1
    assert retry["job"]["upload_order"] == first["job"]["upload_order"] == 1
    assert retry["job"]["claim_id"] != first["job"]["claim_id"]
    assert retry["job"]["claim_started_at_us"] > first["job"]["claim_started_at_us"]
    assert retry["job"]["processing_lease_expires_at"] == (
        store.now_seconds + cache._RESUME_PROCESSING_LEASE_SECONDS
    )
    assert duplicate_retry["action"] == "existing"
    assert duplicate_retry["job"] == retry["job"]


@pytest.mark.asyncio
async def test_recovery_reclaims_only_an_expired_processing_claim(monkeypatch):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    store.now_seconds += cache._RESUME_PROCESSING_LEASE_SECONDS

    recovered = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        recover_stale=True,
    )

    assert recovered["action"] == "start"
    assert recovered["reason"] == "stale_processing_retry"
    assert recovered["job"]["attempt"] == first["job"]["attempt"] + 1
    assert recovered["job"]["claim_id"] != first["job"]["claim_id"]


@pytest.mark.asyncio
async def test_stale_processing_attempt_cannot_finish_after_lease_reclaim(monkeypatch):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    store.now_seconds += cache._RESUME_PROCESSING_LEASE_SECONDS
    retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )

    stale_completion = {**first["job"], "status": "ok"}
    assert await cache.set_resume_job("person-1", stale_completion) is False
    stored = json.loads(store.values[cache._resume_job_key("person-1")])
    assert stored["status"] == "processing"
    assert stored["attempt"] == retry["job"]["attempt"] == 2


@pytest.mark.asyncio
async def test_live_worker_renews_exact_claim_past_original_lease(monkeypatch):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    original_deadline = first["job"]["processing_lease_expires_at"]

    store.now_seconds += cache._RESUME_PROCESSING_LEASE_SECONDS - 30
    renewed = await cache.renew_resume_job_lease(
        "person-1",
        identity_epoch=first["job"]["identity_epoch"],
        upload_order=first["job"]["upload_order"],
        resume_fingerprint=first["job"]["resume_fingerprint"],
        attempt=first["job"]["attempt"],
        claim_id=first["job"]["claim_id"],
    )

    assert renewed is True
    stored = json.loads(store.values[cache._resume_job_key("person-1")])
    assert stored["processing_lease_expires_at"] == (
        store.now_seconds + cache._RESUME_PROCESSING_LEASE_SECONDS
    )
    assert stored["processing_lease_expires_at"] > original_deadline
    assert stored["claim_started_at_us"] == first["job"]["claim_started_at_us"]
    assert store.setex_calls[-1][1] == cache._TTL_RESUME_JOB

    # Recovery uses retry=True every thirty seconds. Crossing the original
    # deadline must still attach while this exact worker keeps heartbeating.
    store.now_seconds = original_deadline + 1
    recovery = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )
    assert recovery["action"] == "existing"
    assert recovery["job"]["claim_id"] == first["job"]["claim_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changed_field", "changed_value"),
    [
        ("identity_epoch", 5),
        ("upload_order", 2),
        ("resume_fingerprint", "different-fingerprint"),
        ("attempt", 2),
        ("claim_id", "0" * 64),
    ],
)
async def test_resume_lease_renewal_rejects_non_owner(
    monkeypatch,
    changed_field,
    changed_value,
):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    before = store.values[cache._resume_job_key("person-1")]
    renewal = {
        "identity_epoch": first["job"]["identity_epoch"],
        "upload_order": first["job"]["upload_order"],
        "resume_fingerprint": first["job"]["resume_fingerprint"],
        "attempt": first["job"]["attempt"],
        "claim_id": first["job"]["claim_id"],
    }
    renewal[changed_field] = changed_value

    assert await cache.renew_resume_job_lease("person-1", **renewal) is False
    assert store.values[cache._resume_job_key("person-1")] == before


@pytest.mark.asyncio
async def test_resume_lease_renewal_cannot_revive_missing_or_terminal_claim(
    monkeypatch,
):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    renewal = {
        "identity_epoch": first["job"]["identity_epoch"],
        "upload_order": first["job"]["upload_order"],
        "resume_fingerprint": first["job"]["resume_fingerprint"],
        "attempt": first["job"]["attempt"],
        "claim_id": first["job"]["claim_id"],
    }
    terminal = {**first["job"], "status": "ok"}
    assert await cache.set_resume_job("person-1", terminal) is True
    terminal_raw = store.values[cache._resume_job_key("person-1")]

    assert await cache.renew_resume_job_lease("person-1", **renewal) is False
    assert store.values[cache._resume_job_key("person-1")] == terminal_raw

    await store.delete(cache._resume_job_key("person-1"))
    assert await cache.renew_resume_job_lease("person-1", **renewal) is False
    assert cache._resume_job_key("person-1") not in store.values


@pytest.mark.asyncio
async def test_claimed_terminal_write_is_fenced_across_key_loss_and_reclaim(
    monkeypatch,
):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    first_completion = {**first["job"], "status": "ok"}
    job_key = cache._resume_job_key("person-1")
    await store.delete(job_key)

    # A claimed worker cannot recreate an evicted key.
    assert await cache.set_resume_job("person-1", first_completion) is False
    store.now_microseconds += 1
    replacement = await cache.claim_resume_job("person-1", _candidate(order=1))
    assert replacement["action"] == "start"
    assert replacement["job"]["claim_id"] != first["job"]["claim_id"]
    assert (
        replacement["job"]["claim_started_at_us"] > first["job"]["claim_started_at_us"]
    )

    # Reusing epoch/order/attempt after key loss cannot fool the claim-id fence.
    assert await cache.set_resume_job("person-1", first_completion) is False
    replacement_completion = {**replacement["job"], "status": "ok"}
    assert await cache.set_resume_job("person-1", replacement_completion) is True


@pytest.mark.asyncio
async def test_resume_job_claim_rejects_a_different_file_for_the_same_reservation(
    monkeypatch,
):
    _install_store(monkeypatch)
    await cache.claim_resume_job("person-1", _candidate(order=1))

    conflict = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1, fingerprint="different-fingerprint"),
    )

    assert conflict["action"] == "rejected"
    assert conflict["reason"] == "resume_fingerprint_conflict"
    assert conflict["job"]["resume_fingerprint"] == "fingerprint-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["error", "partial"])
async def test_explicit_retry_reopens_only_retryable_terminal_work(
    monkeypatch,
    terminal_status,
):
    _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    terminal = {
        **first["job"],
        "status": terminal_status,
        "retryable": True,
    }
    assert await cache.set_resume_job("person-1", terminal) is True

    passive_replay = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
    )
    recovery_sweep = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        recover_stale=True,
    )
    retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )

    assert passive_replay["action"] == "existing"
    assert passive_replay["job"]["status"] == terminal_status
    assert recovery_sweep["action"] == "existing"
    assert recovery_sweep["job"] == passive_replay["job"]
    assert retry["action"] == "start"
    assert retry["reason"] == "retry"
    assert retry["job"]["status"] == "processing"
    assert retry["job"]["attempt"] == 2
    assert retry["job"]["claim_started_at_us"] > first["job"]["claim_started_at_us"]


@pytest.mark.asyncio
async def test_nonretryable_error_and_success_are_replayed_not_restarted(monkeypatch):
    _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    failed = {**first["job"], "status": "error", "retryable": False}
    assert await cache.set_resume_job("person-1", failed) is True
    nonretryable = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )
    assert nonretryable["action"] == "existing"
    assert nonretryable["job"]["status"] == "error"

    newer = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2, fingerprint="fingerprint-2"),
    )
    succeeded = {**newer["job"], "status": "ok"}
    assert await cache.set_resume_job("person-1", succeeded) is True
    success_replay = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2, fingerprint="fingerprint-2"),
        retry=True,
    )
    assert success_replay["action"] == "existing"
    assert success_replay["job"]["status"] == "ok"


@pytest.mark.asyncio
async def test_terminal_job_write_is_bound_to_claim_attempt_and_fingerprint(
    monkeypatch,
):
    store = _install_store(monkeypatch)
    first = await cache.claim_resume_job("person-1", _candidate(order=1))
    failed = {**first["job"], "status": "error", "retryable": True}
    assert await cache.set_resume_job("person-1", failed) is True
    retry = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )
    assert retry["job"]["attempt"] == 2

    stale_attempt = {**first["job"], "status": "ok"}
    wrong_document = {
        **retry["job"],
        "status": "ok",
        "resume_fingerprint": "different-fingerprint",
    }
    wrong_claim = {
        **retry["job"],
        "status": "ok",
        "claim_id": "0" * 64,
    }
    missing_claim = {**retry["job"], "status": "ok"}
    missing_claim.pop("claim_id")
    completed = {
        **retry["job"],
        "status": "ok",
        "claim_started_at_us": 1,
    }

    assert await cache.set_resume_job("person-1", stale_attempt) is False
    assert await cache.set_resume_job("person-1", wrong_document) is False
    assert await cache.set_resume_job("person-1", wrong_claim) is False
    assert await cache.set_resume_job("person-1", missing_claim) is False
    assert await cache.set_resume_job("person-1", completed) is True
    stored = json.loads(store.values[cache._resume_job_key("person-1")])
    assert stored["status"] == "ok"
    assert stored["attempt"] == 2
    assert stored["resume_fingerprint"] == "fingerprint-1"
    assert stored["claim_id"] == retry["job"]["claim_id"]
    assert stored["claim_started_at_us"] == retry["job"]["claim_started_at_us"]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_status", ["processing", "ok"])
async def test_same_order_legacy_job_requires_a_new_reservation(
    monkeypatch,
    legacy_status,
):
    store = _install_store(monkeypatch)
    job_key = cache._resume_job_key("person-1")
    legacy = {
        "status": legacy_status,
        "upload_order": 1,
        "identity_epoch": 4,
        "attempt": 1,
    }
    store.values[job_key] = json.dumps(legacy)

    blocked = await cache.claim_resume_job(
        "person-1",
        _candidate(order=1),
        retry=True,
    )
    new_reservation = await cache.claim_resume_job(
        "person-1",
        _candidate(order=2),
    )

    assert blocked["action"] == "rejected"
    assert blocked["reason"] == "legacy_job_requires_new_reservation"
    assert blocked["job"] == legacy
    assert new_reservation["action"] == "start"
    assert new_reservation["job"]["upload_order"] == 2
    assert new_reservation["job"]["attempt"] == 1
    assert new_reservation["job"]["claim_id"]


@pytest.mark.asyncio
async def test_resume_job_claim_preserves_the_erasure_barrier(monkeypatch):
    store = _install_store(monkeypatch)
    store.values[cache._person_erasure_key("person-1")] = "1"

    result = await cache.claim_resume_job("person-1", _candidate(order=1))

    assert result == {
        "action": "rejected",
        "job": None,
        "reason": "person_erased",
    }
    assert cache._resume_job_key("person-1") not in store.values
