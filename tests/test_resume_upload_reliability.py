from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from fastapi import BackgroundTasks, UploadFile
from starlette.datastructures import Headers

import career_dna_service.main as career_main
from career_dna_service import cache
from career_dna_service.ingestion import resume_jobs, resume_pipeline


RESUME_TEXT = (
    "Platform Engineer with extensive experience building reliable APIs, "
    "distributed systems, observability, and data platforms for global teams."
)
RESUME_FINGERPRINT = hashlib.sha256(RESUME_TEXT.encode("utf-8")).hexdigest()
CLAIM_ID = "1" * 64
CLAIM_STARTED_AT_US = 1_789_000_000_000_001


def _upload(filename: str = "resume.txt") -> UploadFile:
    return UploadFile(
        file=BytesIO(RESUME_TEXT.encode("utf-8")),
        filename=filename,
        headers=Headers({"content-type": "text/plain"}),
    )


async def _authorize(_request, _person_id, **_kwargs):
    return None


async def _identity_epoch(_person_id: str) -> int:
    return 3


def test_terminal_resume_job_record_drops_raw_private_diagnostics():
    record = career_main._resume_job_record(
        {
            "status": "error",
            "reason": "extraction_parse_failed",
            "message": "Please retry.",
            "raw": "private model output",
            "diagnostics": {"resume_text": "private resume text"},
            "validation": {"source_excerpt": "private source line"},
        },
        {
            "upload_order": 7,
            "identity_epoch": 3,
            "resume_fingerprint": RESUME_FINGERPRINT,
            "attempt": 1,
            "claim_id": "claim-1",
        },
    )

    assert record["status"] == "error"
    assert record["reason"] == "extraction_parse_failed"
    assert record["claim_id"] == "claim-1"
    assert "raw" not in record
    assert "diagnostics" not in record
    assert "validation" not in record


def _install_durable_handoff(monkeypatch) -> dict[str, list]:
    calls: dict[str, list] = {
        "persist": [],
        "bind": [],
        "complete": [],
        "discard": [],
    }
    payloads: dict[str, dict] = {}

    async def persist(**kwargs):
        job_id = (
            f"durable:{kwargs['person_id']}:{kwargs['identity_epoch']}:"
            f"{kwargs['upload_order']}:{kwargs['resume_fingerprint'][:12]}"
        )
        calls["persist"].append(kwargs)
        payloads[job_id] = kwargs
        return {"job_id": job_id, **kwargs, "status": "pending"}

    async def bind_claim(source_job_id, *, admitted_job, replace_claim):
        calls["bind"].append({
            "source_job_id": source_job_id,
            "admitted_job": admitted_job,
            "replace_claim": replace_claim,
        })
        payload = payloads[source_job_id]
        return {
            "job_id": source_job_id,
            "person_id": admitted_job["person_id"],
            "identity_epoch": admitted_job["identity_epoch"],
            "upload_order": admitted_job["upload_order"],
            "resume_fingerprint": admitted_job["resume_fingerprint"],
            "resume_text": payload["resume_text"],
            "filename": payload["filename"],
            "format": payload["fmt"],
            "attempt": admitted_job["attempt"],
            "claim_id": admitted_job["claim_id"],
            "should_launch": replace_claim,
        }

    async def complete_if_claim(job_id, claim_id):
        calls["complete"].append((job_id, claim_id))
        return True

    async def discard_unclaimed(job_id):
        calls["discard"].append(job_id)
        return True

    async def renew_resume_job_lease(_person_id, **_claim):
        return True

    monkeypatch.setattr(resume_jobs, "persist", persist)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind_claim)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete_if_claim)
    monkeypatch.setattr(resume_jobs, "discard_unclaimed", discard_unclaimed)
    monkeypatch.setattr(cache, "renew_resume_job_lease", renew_resume_job_lease)
    return calls


def _install_upload_guards(monkeypatch) -> dict[str, list]:
    monkeypatch.setattr(career_main, "authorize_person", _authorize)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        _identity_epoch,
    )
    return _install_durable_handoff(monkeypatch)


@pytest.mark.asyncio
async def test_reserve_endpoint_forwards_the_file_idempotency_key(monkeypatch):
    monkeypatch.setattr(career_main, "authorize_person", _authorize)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        _identity_epoch,
    )
    calls: list[dict] = []

    async def reserve(person_id, *, expected_identity_epoch, idempotency_key=None):
        calls.append({
            "person_id": person_id,
            "identity_epoch": expected_identity_epoch,
            "idempotency_key": idempotency_key,
        })
        return 7

    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    response = await career_main.reserve_resume_upload(
        career_main.ResumeUploadReservationRequest(
            person_id="person-1",
            idempotency_key="a" * 64,
        )
    )

    assert response["upload_order"] == 7
    assert calls == [{
        "person_id": "person-1",
        "identity_epoch": 3,
        "idempotency_key": "a" * 64,
    }]


def test_reservation_query_reuses_a_key_only_in_the_same_identity_epoch():
    implementation = inspect.getsource(resume_pipeline.reserve_resume_upload_order)
    assert "p.latest_resume_reservation_key = $idempotency_key" in implementation
    assert "p.latest_resume_identity_epoch" in implementation
    assert "THEN p.latest_resume_upload_order" in implementation


@pytest.mark.asyncio
async def test_duplicate_processing_upload_reattaches_without_a_second_worker(
    monkeypatch,
):
    durable_calls = _install_upload_guards(monkeypatch)
    background = BackgroundTasks()

    async def claim(_person_id, data, *, retry=False):
        assert retry is True
        assert data["resume_fingerprint"] == RESUME_FINGERPRINT
        return {
            "action": "existing",
            "reason": "already_admitted",
            "job": {
                **data,
                "status": "processing",
                "attempt": 1,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
            },
        }

    monkeypatch.setattr(cache, "claim_resume_job", claim)

    response = await career_main.upload_resume_file(
        background,
        person_id="person/one",
        file=_upload(),
        upload_order=7,
        identity_epoch=3,
        retry=True,
    )
    payload = json.loads(response.body)

    assert response.status_code == 202
    assert background.tasks == []
    assert len(durable_calls["persist"]) == 1
    assert durable_calls["bind"][0]["replace_claim"] is False
    assert payload["attempt"] == 1
    assert payload["poll"] == (
        "/career-dna/ingest/resume/status/person%2Fone"
        "?upload_order=7&identity_epoch=3"
    )


@pytest.mark.asyncio
async def test_explicit_retry_schedules_only_the_claimed_attempt(monkeypatch):
    durable_calls = _install_upload_guards(monkeypatch)
    processed: list[dict] = []

    async def claim(_person_id, data, *, retry=False):
        assert retry is True
        return {
            "action": "start",
            "reason": "retry",
            "job": {
                **data,
                "status": "processing",
                "attempt": 2,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
            },
        }

    async def process(**kwargs):
        processed.append(kwargs)

    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(career_main, "_process_resume_upload", process)
    background = BackgroundTasks()

    response = await career_main.upload_resume_file(
        background,
        person_id="person-1",
        file=_upload(),
        upload_order=7,
        identity_epoch=3,
        retry=True,
    )
    await background()

    assert response.status_code == 202
    assert len(processed) == 1
    assert processed[0]["upload_order"] == 7
    assert processed[0]["identity_epoch"] == 3
    assert processed[0]["attempt"] == 2
    assert processed[0]["claim_id"] == CLAIM_ID
    assert processed[0]["durable_job_id"].startswith("durable:person-1:3:7:")
    assert processed[0]["durable_claim_id"] == CLAIM_ID
    assert durable_calls["bind"][0]["admitted_job"]["claim_started_at_us"] == (
        CLAIM_STARTED_AT_US
    )


@pytest.mark.asyncio
async def test_completed_duplicate_returns_the_result_without_new_work(monkeypatch):
    durable_calls = _install_upload_guards(monkeypatch)
    background = BackgroundTasks()

    async def claim(_person_id, data, *, retry=False):
        assert retry is True
        return {
            "action": "existing",
            "reason": "already_admitted",
            "job": {
                **data,
                "status": "ok",
                "attempt": 1,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
                "work_history_entries": 2,
            },
        }

    monkeypatch.setattr(cache, "claim_resume_job", claim)

    response = await career_main.upload_resume_file(
        background,
        person_id="person-1",
        file=_upload(),
        upload_order=7,
        identity_epoch=3,
        retry=True,
    )
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert background.tasks == []
    assert payload["status"] == "ok"
    assert payload["work_history_entries"] == 2
    assert durable_calls["complete"] == [
        (durable_calls["bind"][0]["source_job_id"], CLAIM_ID)
    ]


@pytest.mark.asyncio
async def test_status_poll_is_bound_to_one_order_and_identity(monkeypatch):
    monkeypatch.setattr(career_main, "authorize_person", _authorize)

    @asynccontextmanager
    async def guard(_person_id, *, expected_identity_epoch=None):
        if expected_identity_epoch != 4:
            raise career_main.semantic_memory.PersonIdentitySupersededError(
                "stale identity"
            )
        yield 4

    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_ingestion_guard",
        guard,
    )

    async def get_job(_person_id):
        return {
            "status": "ok",
            "filename": "newer-private-resume.pdf",
            "upload_order": 8,
            "identity_epoch": 4,
        }

    monkeypatch.setattr(cache, "get_resume_job", get_job)

    exact = await career_main.resume_upload_status(
        "person-1",
        upload_order=8,
        identity_epoch=4,
    )
    stale = await career_main.resume_upload_status(
        "person-1",
        upload_order=7,
        identity_epoch=3,
    )

    assert exact["status"] == "ok"
    assert "filename" not in exact
    assert stale == {
        "status": "superseded",
        "reason": "resume_identity_epoch_conflict",
        "person_id": "person-1",
        "upload_order": 7,
        "identity_epoch": 3,
    }
    assert "filename" not in stale


@pytest.mark.asyncio
async def test_status_store_failure_is_retryable_not_no_job(monkeypatch):
    monkeypatch.setattr(career_main, "authorize_person", _authorize)

    @asynccontextmanager
    async def guard(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 3
        yield 3

    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_ingestion_guard",
        guard,
    )

    async def unavailable(_person_id):
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(cache, "get_resume_job", unavailable)

    with pytest.raises(career_main.HTTPException) as failure:
        await career_main.resume_upload_status(
            "person-1",
            upload_order=7,
            identity_epoch=3,
        )

    assert failure.value.status_code == 503
    assert "temporarily unavailable" in failure.value.detail


@pytest.mark.asyncio
async def test_status_read_is_identity_guarded_and_redacts_cached_diagnostics(
    monkeypatch,
):
    monkeypatch.setattr(career_main, "authorize_person", _authorize)
    events: list[str] = []

    @asynccontextmanager
    async def guard(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 3
        events.append("guard-enter")
        yield 3
        events.append("guard-exit")

    async def get_job(_person_id):
        events.append("redis-read")
        return {
            "status": "error",
            "reason": "extraction_parse_failed",
            "message": "Please retry.",
            "retryable": True,
            "upload_order": 7,
            "identity_epoch": 3,
            "filename": "private-name.pdf",
            "raw": "private model output",
            "diagnostics": {"resume_text": "private resume text"},
        }

    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_ingestion_guard",
        guard,
    )
    monkeypatch.setattr(cache, "get_resume_job", get_job)

    status = await career_main.resume_upload_status(
        "person-1",
        upload_order=7,
        identity_epoch=3,
    )

    assert events == ["guard-enter", "redis-read", "guard-exit"]
    assert status == {
        "person_id": "person-1",
        "status": "error",
        "reason": "extraction_parse_failed",
        "message": "Please retry.",
        "retryable": True,
        "upload_order": 7,
        "identity_epoch": 3,
    }


@pytest.mark.asyncio
async def test_resume_worker_heartbeat_renews_only_until_claim_is_lost(monkeypatch):
    renewals: list[dict] = []

    async def renew(person_id, **claim):
        renewals.append({"person_id": person_id, **claim})
        return len(renewals) == 1

    monkeypatch.setattr(cache, "renew_resume_job_lease", renew)

    await career_main._resume_job_lease_heartbeat(
        person_id="person-1",
        identity_epoch=3,
        upload_order=7,
        resume_fingerprint=RESUME_FINGERPRINT,
        attempt=2,
        claim_id=CLAIM_ID,
        interval_seconds=0,
    )

    expected = {
        "person_id": "person-1",
        "identity_epoch": 3,
        "upload_order": 7,
        "resume_fingerprint": RESUME_FINGERPRINT,
        "attempt": 2,
        "claim_id": CLAIM_ID,
    }
    assert renewals == [expected, expected]


@pytest.mark.asyncio
async def test_lost_resume_claim_cancels_the_expensive_owner(monkeypatch):
    renewal_seen = asyncio.Event()

    async def lost_claim(_person_id, **_claim):
        renewal_seen.set()
        return False

    async def run_worker_until_cancelled():
        owner = asyncio.current_task()
        heartbeat = asyncio.create_task(
            career_main._resume_job_lease_heartbeat(
                person_id="person-1",
                identity_epoch=3,
                upload_order=7,
                resume_fingerprint=RESUME_FINGERPRINT,
                attempt=2,
                claim_id=CLAIM_ID,
                interval_seconds=0,
                owner_task=owner,
            )
        )
        try:
            await asyncio.Event().wait()
        finally:
            await career_main._cancel_resume_job_heartbeat(heartbeat)

    monkeypatch.setattr(cache, "renew_resume_job_lease", lost_claim)
    owner = asyncio.create_task(run_worker_until_cancelled())

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(owner, timeout=1)

    assert renewal_seen.is_set()
    assert owner.cancelled()


@pytest.mark.asyncio
async def test_stale_bound_claim_is_checked_before_provider_work(monkeypatch):
    provider_started = False
    durable_cleanup: list[tuple[str, str]] = []

    async def lost_claim(_person_id, **_claim):
        return False

    async def ingest(**_kwargs):
        nonlocal provider_started
        provider_started = True
        raise AssertionError("a stale claim must not start extraction")

    async def complete(job_id, claim_id):
        durable_cleanup.append((job_id, claim_id))
        return True

    monkeypatch.setattr(cache, "renew_resume_job_lease", lost_claim)
    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete)

    await career_main._process_resume_upload(
        person_id="person-1",
        resume_text=RESUME_TEXT,
        upload_order=7,
        identity_epoch=3,
        filename="resume.txt",
        fmt="txt",
        attempt=2,
        claim_id=CLAIM_ID,
        durable_job_id="durable-job-1",
        durable_claim_id=CLAIM_ID,
    )

    assert provider_started is False
    # Recovery needs this payload to start the cache's actual winning claim.
    assert durable_cleanup == []
