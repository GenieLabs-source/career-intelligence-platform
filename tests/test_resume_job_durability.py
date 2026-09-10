from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager

import pytest

from career_dna_service.ingestion import resume_jobs


def _payload(
    *,
    person_id: str = "person-1",
    upload_order: int = 1,
    age_seconds: int = 86_400,
) -> dict:
    resume_text = "A sufficiently complete extracted resume payload. " * 4
    resume_fingerprint = hashlib.sha256(resume_text.encode("utf-8")).hexdigest()
    identity_epoch = 3
    return {
        "job_id": resume_jobs.logical_job_id(
            person_id,
            identity_epoch=identity_epoch,
            upload_order=upload_order,
            resume_fingerprint=resume_fingerprint,
        ),
        "person_id": person_id,
        "identity_epoch": identity_epoch,
        "upload_order": upload_order,
        "resume_fingerprint": resume_fingerprint,
        "resume_text": resume_text,
        "filename": "resume.pdf",
        "format": "pdf",
        "active_attempt": None,
        "active_claim_id": None,
        "created_at": "2026-03-01T00:00:00+00:00",
        "age_seconds": age_seconds,
    }


def _admitted_job(
    payload: dict,
    *,
    attempt: int = 1,
    claim_id: str = "a" * 64,
    upload_order: int | None = None,
    claim_started_at_us: int = 1_772_323_201_000_001,
) -> dict:
    return {
        "person_id": payload["person_id"],
        "identity_epoch": payload["identity_epoch"],
        "upload_order": upload_order or payload["upload_order"],
        "resume_fingerprint": payload["resume_fingerprint"],
        "status": "processing",
        "attempt": attempt,
        "claim_id": claim_id,
        "started_at": "2026-03-01T00:00:01+00:00",
        "claim_started_at_us": claim_started_at_us,
    }


@pytest.mark.asyncio
async def test_persist_writes_private_payload_under_current_identity_guard(monkeypatch):
    payload = _payload()
    calls = []

    @asynccontextmanager
    async def guard(person_id, *, expected_identity_epoch):
        calls.append(("guard", person_id, expected_identity_epoch))
        yield expected_identity_epoch

    async def run_write(query, params):
        calls.append(("write", query, params))
        return [
            {
                "job_id": params["job_id"],
                "person_id": params["person_id"],
                "identity_epoch": params["identity_epoch"],
                "upload_order": params["upload_order"],
                "resume_fingerprint": params["resume_fingerprint"],
                "status": "pending",
            }
        ]

    from memory import semantic

    monkeypatch.setattr(semantic, "person_ingestion_guard", guard)
    monkeypatch.setattr(resume_jobs, "run_write", run_write)

    result = await resume_jobs.persist(
        person_id=payload["person_id"],
        resume_text=payload["resume_text"],
        upload_order=payload["upload_order"],
        identity_epoch=payload["identity_epoch"],
        resume_fingerprint=payload["resume_fingerprint"],
        filename=payload["filename"],
        fmt=payload["format"],
    )

    assert result["job_id"] == payload["job_id"]
    assert calls[0] == ("guard", "person-1", 3)
    _, query, params = calls[1]
    assert "HAS_RESUME_INGEST_JOB" in query
    assert "job.person_id = $person_id" in query
    assert params["resume_text"] == payload["resume_text"]
    assert payload["resume_text"] not in result.values()


def test_resume_ingest_job_is_covered_by_generic_person_graph_erasure():
    from career_dna_service import main

    generic_cleanup = next(
        query
        for query in main._PERSON_GRAPH_CLEANUP_QUERIES
        if "MATCH (node)" in query and "node.person_id = $person_id" in query
    )

    assert "NOT node:Person" in generic_cleanup
    assert "job.person_id = $person_id" in resume_jobs._PERSIST_JOB_QUERY


@pytest.mark.asyncio
async def test_recovery_claims_crashed_payload_and_starts_one_worker(monkeypatch):
    payload = _payload()
    claims = []
    launched = []

    async def scan(_query, params):
        assert params == {"limit": 25}
        return [payload]

    async def claim(person_id, data, *, retry, recover_stale):
        claims.append((person_id, data, retry, recover_stale))
        return {
            "action": "start",
            "job": {
                **data,
                "attempt": 2,
                "claim_id": "b" * 64,
                "claim_started_at_us": 1_772_323_202_000_001,
            },
        }

    async def bind(job_id, *, admitted_job, replace_claim):
        assert job_id == payload["job_id"]
        assert admitted_job["attempt"] == 2
        assert admitted_job["claim_id"] == "b" * 64
        assert replace_claim is True
        return {
            **payload,
            "attempt": 2,
            "claim_id": "b" * 64,
            "should_launch": True,
        }

    def launch(job):
        launched.append(job)

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind)
    monkeypatch.setattr(resume_jobs, "_launch_recovered_job", launch)

    stats = await resume_jobs.recover_pending()

    assert stats == {
        "scanned": 1,
        "started": 1,
        "existing": 0,
        "rejected": 0,
        "cleaned": 0,
        "failed": 0,
    }
    assert claims[0][0] == payload["person_id"]
    assert claims[0][1]["resume_fingerprint"] == payload["resume_fingerprint"]
    assert claims[0][1]["extracted_chars"] == len(payload["resume_text"])
    assert claims[0][2:] == (False, True)
    assert launched == [
        {
            **payload,
            "attempt": 2,
            "claim_id": "b" * 64,
            "should_launch": True,
        }
    ]


@pytest.mark.asyncio
async def test_recovery_reattaches_to_fresh_claim_without_duplicate_work(monkeypatch):
    payload = _payload()
    launched = []

    async def scan(_query, _params):
        return [payload]

    async def claim(_person_id, data, *, retry, recover_stale):
        assert retry is False
        assert recover_stale is True
        return {
            "action": "existing",
            "job": {
                **data,
                "attempt": 1,
                "claim_id": "c" * 64,
                "claim_started_at_us": 1_772_323_201_000_001,
            },
        }

    async def bind(job_id, *, admitted_job, replace_claim):
        assert replace_claim is True
        return {
            **payload,
            "attempt": admitted_job["attempt"],
            "claim_id": admitted_job["claim_id"],
            "should_launch": False,
        }

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind)
    monkeypatch.setattr(
        resume_jobs,
        "_launch_recovered_job",
        lambda *args, **kwargs: launched.append((args, kwargs)),
    )

    stats = await resume_jobs.recover_pending()

    assert stats["existing"] == 1
    assert stats["started"] == 0
    assert launched == []


@pytest.mark.asyncio
async def test_recovery_cleans_terminal_retryable_job_without_reopening_it(monkeypatch):
    payload = _payload()
    active_claim_id = "t" * 64
    completed = []

    async def scan(_query, _params):
        return [payload]

    async def claim(_person_id, data, *, retry, recover_stale):
        assert retry is False
        assert recover_stale is True
        return {
            "action": "existing",
            "job": {
                **data,
                "status": "error",
                "retryable": True,
                "attempt": 1,
                "claim_id": active_claim_id,
                "claim_started_at_us": 1_772_323_201_000_001,
            },
        }

    async def bind(_job_id, *, admitted_job, replace_claim):
        assert admitted_job["status"] == "error"
        assert replace_claim is False
        return {
            **payload,
            "attempt": admitted_job["attempt"],
            "claim_id": admitted_job["claim_id"],
            "should_launch": False,
        }

    async def complete(job_id, claim_id):
        completed.append((job_id, claim_id))
        return True

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete)
    monkeypatch.setattr(
        resume_jobs,
        "_launch_recovered_job",
        lambda _job: pytest.fail("terminal recovery must not launch work"),
    )

    stats = await resume_jobs.recover_pending()

    assert stats["started"] == 0
    assert stats["existing"] == 1
    assert stats["cleaned"] == 1
    assert completed == [(payload["job_id"], active_claim_id)]


@pytest.mark.asyncio
async def test_recovery_launches_existing_new_claim_when_first_binder_crashed(
    monkeypatch,
):
    payload = _payload()
    payload["active_claim_id"] = "a" * 64
    payload["active_attempt"] = 1
    launched = []

    async def scan(_query, _params):
        return [payload]

    async def claim(_person_id, data, *, retry, recover_stale):
        assert retry is False
        assert recover_stale is True
        return {
            "action": "existing",
            "job": {
                **data,
                "attempt": 1,
                "claim_id": "u" * 64,
                "claim_started_at_us": 1_772_323_201_000_001,
            },
        }

    async def bind(_job_id, *, admitted_job, replace_claim):
        assert replace_claim is True
        # Neo4j still has claim A, while Redis authoritatively returned the
        # later processing claim B as existing after B's first scheduler died.
        assert payload["active_claim_id"] != admitted_job["claim_id"]
        return {
            **payload,
            "attempt": admitted_job["attempt"],
            "claim_id": admitted_job["claim_id"],
            "should_launch": True,
        }

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind)
    monkeypatch.setattr(resume_jobs, "_launch_recovered_job", launched.append)

    stats = await resume_jobs.recover_pending()

    assert stats["started"] == 1
    assert stats["existing"] == 0
    assert launched[0]["claim_id"] == "u" * 64


@pytest.mark.asyncio
async def test_newer_claim_fences_old_worker_payload_cleanup(monkeypatch):
    payload = _payload()
    graph_state = {
        "attempt": None,
        "claim_id": None,
        "started_at_us": None,
        "present": True,
    }

    async def run_write(query, params):
        if query == resume_jobs._BIND_CLAIM_QUERY:
            if not graph_state["present"]:
                return []
            same_claim = graph_state["claim_id"] == params["claim_id"]
            later_start = (
                graph_state["started_at_us"] is None
                or params["claim_started_at_us"] > graph_state["started_at_us"]
            )
            if (
                graph_state["claim_id"]
                and not same_claim
                and not (params["replace_claim"] and later_start)
            ):
                return []
            graph_state.update(
                attempt=params["attempt"],
                claim_id=params["claim_id"],
                started_at_us=params["claim_started_at_us"],
            )
            return [
                {
                    "job_id": params["job_id"],
                    "claim_id": params["claim_id"],
                    "should_launch": not same_claim,
                    "person_id": payload["person_id"],
                    "identity_epoch": payload["identity_epoch"],
                    "upload_order": params["upload_order"],
                    "resume_fingerprint": payload["resume_fingerprint"],
                    "resume_text": payload["resume_text"],
                    "filename": payload["filename"],
                    "format": payload["format"],
                }
            ]
        if query == resume_jobs._COMPLETE_CLAIM_QUERY:
            if graph_state["present"] and graph_state["claim_id"] == params["claim_id"]:
                graph_state["present"] = False
                return [{"job_id": params["job_id"]}]
            return []
        raise AssertionError("unexpected graph write")

    monkeypatch.setattr(resume_jobs, "run_write", run_write)

    first = _admitted_job(payload, claim_id="1" * 64)
    second = _admitted_job(
        payload,
        attempt=1,
        claim_id="2" * 64,
        claim_started_at_us=1_772_323_501_000_001,
    )
    first_bound = await resume_jobs.bind_claim(
        payload["job_id"],
        admitted_job=first,
        replace_claim=True,
    )
    second_bound = await resume_jobs.bind_claim(
        payload["job_id"],
        admitted_job=second,
        replace_claim=True,
    )

    assert first_bound["claim_id"] == first["claim_id"]
    assert second_bound["claim_id"] == second["claim_id"]
    assert (
        await resume_jobs.complete_if_claim(payload["job_id"], first["claim_id"])
        is False
    )
    assert graph_state["present"] is True
    assert (
        await resume_jobs.complete_if_claim(payload["job_id"], second["claim_id"])
        is True
    )
    assert graph_state["present"] is False


@pytest.mark.asyncio
async def test_claimed_payload_is_discarded_only_when_person_proves_newer_order(
    monkeypatch,
):
    payload = _payload(upload_order=1)
    payload["active_claim_id"] = "a" * 64
    graph_state = {
        "present": True,
        "latest_identity_epoch": payload["identity_epoch"],
        "latest_upload_order": 2,
    }

    async def run_write(query, params):
        assert query == resume_jobs._DISCARD_SUPERSEDED_QUERY
        assert params == {"job_id": payload["job_id"]}
        proven_older = (
            payload["identity_epoch"] == graph_state["latest_identity_epoch"]
            and payload["upload_order"] < graph_state["latest_upload_order"]
        )
        if graph_state["present"] and proven_older:
            graph_state["present"] = False
            return [{"job_id": payload["job_id"]}]
        return []

    monkeypatch.setattr(resume_jobs, "run_write", run_write)

    assert await resume_jobs.discard_superseded(payload["job_id"]) is True
    assert graph_state["present"] is False
    assert "active_claim_id IS NULL" not in resume_jobs._DISCARD_SUPERSEDED_QUERY
    assert "job.upload_order < person.latest_resume_upload_order" in (
        resume_jobs._DISCARD_SUPERSEDED_QUERY
    )


@pytest.mark.asyncio
async def test_recovery_discards_active_job_rejected_as_older_upload(monkeypatch):
    payload = _payload(upload_order=1)
    payload["active_claim_id"] = "a" * 64
    payload["active_attempt"] = 1
    discarded = []

    async def scan(_query, _params):
        return [payload]

    async def claim(_person_id, _data, *, retry, recover_stale):
        assert retry is False
        assert recover_stale is True
        return {
            "action": "rejected",
            "reason": "older_upload",
            "job": {
                "identity_epoch": payload["identity_epoch"],
                "upload_order": 2,
                "status": "processing",
            },
        }

    async def discard_superseded(job_id):
        discarded.append(job_id)
        return True

    async def reject_unclaimed_cleanup(_job_id):
        raise AssertionError("a claimed superseded job needs the proven older path")

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "discard_superseded", discard_superseded)
    monkeypatch.setattr(resume_jobs, "discard_unclaimed", reject_unclaimed_cleanup)

    stats = await resume_jobs.recover_pending()

    assert stats["rejected"] == 1
    assert stats["failed"] == 0
    assert discarded == [payload["job_id"]]


@pytest.mark.asyncio
async def test_bind_uses_cache_canonical_order_and_exact_random_claim(monkeypatch):
    incoming = _payload(upload_order=2)
    admitted = _admitted_job(
        incoming,
        upload_order=1,
        claim_id="r" * 64,
    )
    writes = []

    async def run_write(query, params):
        writes.append((query, params))
        return [
            {
                "job_id": params["job_id"],
                "claim_id": params["claim_id"],
                "should_launch": True,
                "person_id": incoming["person_id"],
                "identity_epoch": incoming["identity_epoch"],
                "upload_order": params["upload_order"],
                "resume_fingerprint": incoming["resume_fingerprint"],
                "resume_text": incoming["resume_text"],
                "filename": incoming["filename"],
                "format": incoming["format"],
            }
        ]

    monkeypatch.setattr(resume_jobs, "run_write", run_write)

    bound = await resume_jobs.bind_claim(
        incoming["job_id"],
        admitted_job=admitted,
        replace_claim=False,
    )

    expected_canonical_id = resume_jobs.logical_job_id(
        incoming["person_id"],
        identity_epoch=incoming["identity_epoch"],
        upload_order=1,
        resume_fingerprint=incoming["resume_fingerprint"],
    )
    assert bound["job_id"] == expected_canonical_id
    assert bound["upload_order"] == 1
    assert bound["claim_id"] == "r" * 64
    _, params = writes[0]
    assert params["source_job_id"] == incoming["job_id"]
    assert params["job_id"] == expected_canonical_id
    assert params["claim_id"] == admitted["claim_id"]
    assert "DETACH DELETE source" in resume_jobs._BIND_CLAIM_QUERY


@pytest.mark.asyncio
async def test_recovery_worker_uses_lazy_main_entrypoint(monkeypatch):
    payload = _payload()
    called = []

    async def process(**kwargs):
        called.append(kwargs)

    from career_dna_service import main

    monkeypatch.setattr(main, "_process_resume_upload", process)
    active_claim_id = "d" * 64
    worker_job = {
        **payload,
        "attempt": 4,
        "claim_id": active_claim_id,
    }

    await resume_jobs._invoke_resume_worker(worker_job)

    assert called == [
        {
            "person_id": payload["person_id"],
            "resume_text": payload["resume_text"],
            "upload_order": payload["upload_order"],
            "identity_epoch": payload["identity_epoch"],
            "filename": payload["filename"],
            "fmt": payload["format"],
            "attempt": 4,
            "claim_id": active_claim_id,
            "durable_job_id": payload["job_id"],
            "durable_claim_id": active_claim_id,
        }
    ]


def test_recovery_launcher_observes_detached_task(monkeypatch):
    payload = _payload()
    completed = []

    async def invoke(job):
        completed.append((job["attempt"], job["claim_id"]))

    async def exercise():
        monkeypatch.setattr(resume_jobs, "_invoke_resume_worker", invoke)
        active_claim_id = "e" * 64
        resume_jobs._launch_recovered_job(
            {
                **payload,
                "attempt": 1,
                "claim_id": active_claim_id,
            }
        )
        await asyncio.gather(*tuple(resume_jobs._active_recovery_tasks))
        await asyncio.sleep(0)
        assert completed == [(1, active_claim_id)]
        assert not resume_jobs._active_recovery_tasks

    asyncio.run(exercise())


def test_scheduler_registers_recovery_and_cancels_workers_on_stop(monkeypatch):
    from career_dna_service.job_scraper import scheduler

    jobs = []
    lifecycle = []

    class FakeScheduler:
        running = False

        def add_job(self, callback, trigger, **kwargs):
            jobs.append((callback, trigger, kwargs))

        def start(self):
            self.running = True
            lifecycle.append("start")

        def shutdown(self, *, wait):
            self.running = False
            lifecycle.append(("shutdown", wait))

    monkeypatch.setattr(scheduler, "AsyncIOScheduler", FakeScheduler)
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(
        scheduler,
        "cancel_recovery_tasks",
        lambda: lifecycle.append("cancel") or 0,
    )

    scheduler.start_scheduler()

    recovery = next(item for item in jobs if item[2]["id"] == "resume_ingest_recovery")
    assert recovery[1] == "interval"
    assert recovery[2] == {
        "seconds": 30,
        "id": "resume_ingest_recovery",
        "max_instances": 1,
        "coalesce": True,
    }

    scheduler.stop_scheduler()

    assert lifecycle == ["start", ("shutdown", False), "cancel"]


@pytest.mark.asyncio
async def test_shutdown_cancels_and_boundedly_drains_detached_workers(monkeypatch):
    payload = _payload()
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def invoke(_job):
        started.set()
        await blocker.wait()

    monkeypatch.setattr(resume_jobs, "_invoke_resume_worker", invoke)
    resume_jobs._launch_recovered_job(
        {
            **payload,
            "attempt": 1,
            "claim_id": "f" * 64,
        }
    )
    await started.wait()

    assert resume_jobs.cancel_recovery_tasks() == 1
    drained = await resume_jobs.drain_recovery_tasks(timeout_seconds=1)
    await asyncio.sleep(0)

    assert drained == {"completed": 1, "pending": 0}
    assert not resume_jobs._active_recovery_tasks


@pytest.mark.asyncio
async def test_shutdown_tracks_and_cancels_scheduler_owned_scan(monkeypatch):
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def recover_pending():
        started.set()
        await blocker.wait()
        return {}

    monkeypatch.setattr(resume_jobs, "recover_pending", recover_pending)
    task = asyncio.create_task(resume_jobs.run_scheduled_recovery())
    await started.wait()

    assert task in resume_jobs._active_recovery_tasks
    assert resume_jobs.cancel_recovery_tasks() == 1
    drained = await resume_jobs.drain_recovery_tasks(timeout_seconds=1)
    await asyncio.sleep(0)

    assert task.cancelled()
    assert drained == {"completed": 1, "pending": 0}
    assert not resume_jobs._active_recovery_tasks


@pytest.mark.asyncio
async def test_recovery_leaves_a_live_uploads_unclaimed_node_alone(monkeypatch):
    """The sweep must not delete a node a live request is about to bind.

    Job ids are logical, so an upload that re-persists the same document
    recreates the very id an in-flight scan is holding from its snapshot. The
    sweep used to bind the terminal claim onto that fresh node and complete it,
    DETACH DELETEing the node the live request was about to bind - which failed
    that upload with a 503 and then succeeded on the next attempt.
    """
    payload = _payload(age_seconds=2)
    completed: list[tuple[str, str]] = []

    async def scan(_query, _params):
        return [payload]

    async def claim(_person_id, data, *, retry, recover_stale):
        return {
            "action": "existing",
            "job": {
                **data,
                "status": "error",
                "retryable": True,
                "attempt": 1,
                "claim_id": "t" * 64,
                "claim_started_at_us": 1_772_323_201_000_001,
            },
        }

    async def bind(_job_id, *, admitted_job, replace_claim):
        pytest.fail("a live upload's node must not be bound by recovery")

    async def complete(job_id, claim_id):
        completed.append((job_id, claim_id))
        return True

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete)

    stats = await resume_jobs.recover_pending()

    assert completed == []
    assert stats["cleaned"] == 0
    assert stats["existing"] == 1
    assert stats["failed"] == 0


@pytest.mark.asyncio
async def test_recovery_still_cleans_an_aged_orphan(monkeypatch):
    """Debris from a dead process is still collected once it is old enough."""
    payload = _payload(age_seconds=_grace() + 60)
    completed: list[tuple[str, str]] = []

    async def scan(_query, _params):
        return [payload]

    async def claim(_person_id, data, *, retry, recover_stale):
        return {
            "action": "existing",
            "job": {**data, "status": "ok", "attempt": 1, "claim_id": "t" * 64},
        }

    async def bind(_job_id, *, admitted_job, replace_claim):
        return {
            **payload,
            "attempt": admitted_job["attempt"],
            "claim_id": admitted_job["claim_id"],
            "should_launch": False,
        }

    async def complete(job_id, claim_id):
        completed.append((job_id, claim_id))
        return True

    from career_dna_service import cache

    monkeypatch.setattr(resume_jobs, "run_query", scan)
    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete)

    stats = await resume_jobs.recover_pending()

    assert len(completed) == 1
    assert stats["cleaned"] == 1


def _grace() -> int:
    return resume_jobs._LIVE_ADMISSION_GRACE_SECONDS
