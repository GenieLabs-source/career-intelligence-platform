from __future__ import annotations

"""Durable hand-off and recovery for accepted resume uploads.

Redis is the authority for which attempt may execute and for the browser-visible
status. Neo4j keeps the extracted text until that admitted attempt records a
terminal status. Keeping those responsibilities separate means an ECS process
can disappear after accepting an upload without losing the only copy of the
payload or allowing two recovery schedulers to start the same attempt.
"""

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from ..graph.neo4j_client import run_query, run_write


logger = logging.getLogger(__name__)

_RECOVERY_BATCH_SIZE = 25
_MAX_RECOVERY_BATCH_SIZE = 100
_TERMINAL_JOB_STATUSES = frozenset({"ok", "partial", "error", "superseded"})
# How long a live upload may sit between persist() and bind_claim() before this
# sweep is allowed to treat its claimless node as debris. Admission is a couple
# of store round trips, so this is orders of magnitude more room than it needs.
_LIVE_ADMISSION_GRACE_SECONDS = 120
_active_recovery_tasks: set[asyncio.Task[Any]] = set()


class ReservationNotCurrent(ValueError):
    """The upload's reservation is no longer the person's latest.

    They picked a second file, or a second tab reserved, before this POST
    landed. Nothing is wrong with the service, so this must not read as an
    outage: reported as a 503 "please retry", the retry re-sent the same dead
    order and got the same answer every time.
    """


_PERSIST_JOB_QUERY = """
MATCH (person:Person {id: $person_id})
WHERE person.deleted_at IS NULL
  AND coalesce(person.latest_resume_identity_epoch, 0) = $identity_epoch
  AND person.latest_resume_upload_order = $upload_order
OPTIONAL MATCH (person)-[:HAS_RESUME_INGEST_JOB]->(conflict:ResumeIngestJob {
  identity_epoch: $identity_epoch,
  upload_order: $upload_order
})
WITH person, conflict
WHERE conflict IS NULL OR conflict.id = $job_id
MERGE (job:ResumeIngestJob {id: $job_id})
ON CREATE SET
  job.person_id = $person_id,
  job.identity_epoch = $identity_epoch,
  job.upload_order = $upload_order,
  job.resume_fingerprint = $resume_fingerprint,
  job.resume_text = $resume_text,
  job.filename = $filename,
  job.format = $format,
  job.status = 'pending',
  job.created_at = datetime(),
  job.updated_at = datetime()
WITH person, job
WHERE job.person_id = $person_id
  AND job.identity_epoch = $identity_epoch
  AND job.upload_order = $upload_order
  AND job.resume_fingerprint = $resume_fingerprint
  AND job.resume_text = $resume_text
MERGE (person)-[:HAS_RESUME_INGEST_JOB]->(job)
SET job.updated_at = datetime()
RETURN job.id AS job_id,
       job.person_id AS person_id,
       job.identity_epoch AS identity_epoch,
       job.upload_order AS upload_order,
       job.resume_fingerprint AS resume_fingerprint,
       job.status AS status
"""


_BIND_CLAIM_QUERY = """
MATCH (person:Person)-[:HAS_RESUME_INGEST_JOB]->(source:ResumeIngestJob {
  id: $source_job_id
})
WHERE source.status = 'pending'
  AND source.person_id = $person_id
  AND source.identity_epoch = $identity_epoch
  AND source.resume_fingerprint = $resume_fingerprint
  AND source.upload_order >= $upload_order
MERGE (job:ResumeIngestJob {id: $job_id})
ON CREATE SET
  job.person_id = source.person_id,
  job.identity_epoch = $identity_epoch,
  job.upload_order = $upload_order,
  job.resume_fingerprint = source.resume_fingerprint,
  job.resume_text = source.resume_text,
  job.filename = source.filename,
  job.format = source.format,
  job.status = 'pending',
  job.created_at = source.created_at,
  job.updated_at = datetime()
WITH person, source, job
WHERE job.status = 'pending'
  AND job.person_id = $person_id
  AND job.identity_epoch = $identity_epoch
  AND job.upload_order = $upload_order
  AND job.resume_fingerprint = $resume_fingerprint
  AND job.resume_text = source.resume_text
MERGE (person)-[:HAS_RESUME_INGEST_JOB]->(job)
// Referencing the existing value in a SET makes Neo4j acquire the node's write
// lock before evaluating the claim fence, preventing two service replicas from
// both observing an empty prior claim and both becoming the launcher.
SET job.claim_bind_revision = coalesce(job.claim_bind_revision, 0) + 1
WITH source, job, job.active_claim_id AS prior_claim_id,
  CASE
    WHEN job.active_claim_id IS NULL THEN true
    WHEN job.active_claim_id = $claim_id THEN true
    WHEN $replace_claim AND (
      job.active_claim_started_at_us IS NULL OR
      $claim_started_at_us > job.active_claim_started_at_us OR
      (
        $claim_started_at_us = job.active_claim_started_at_us AND
        coalesce(job.active_attempt, 0) < $attempt
      )
    ) THEN true
    ELSE false
  END AS may_bind
FOREACH (_ IN CASE WHEN may_bind THEN [1] ELSE [] END |
      SET job.active_attempt = $attempt,
      job.active_claim_id = $claim_id,
      job.active_claim_started_at_us = $claim_started_at_us,
      job.claimed_at = datetime(),
      job.updated_at = datetime()
)
WITH source, job, prior_claim_id, may_bind
FOREACH (_ IN CASE WHEN may_bind AND source.id <> job.id THEN [1] ELSE [] END |
  DETACH DELETE source
)
RETURN CASE WHEN may_bind THEN job.id ELSE null END AS job_id,
       CASE WHEN may_bind THEN job.active_claim_id ELSE null END AS claim_id,
       CASE WHEN may_bind AND (
         prior_claim_id IS NULL OR prior_claim_id <> $claim_id
       ) THEN true ELSE false END AS should_launch,
       job.person_id AS person_id,
       job.identity_epoch AS identity_epoch,
       job.upload_order AS upload_order,
       job.resume_fingerprint AS resume_fingerprint,
       job.resume_text AS resume_text,
       job.filename AS filename,
       job.format AS format
"""


_COMPLETE_CLAIM_QUERY = """
MATCH (job:ResumeIngestJob {id: $job_id})
WHERE job.status = 'pending'
  AND job.active_claim_id = $claim_id
WITH job, job.id AS completed_job_id
DETACH DELETE job
RETURN completed_job_id AS job_id
"""


_DISCARD_UNCLAIMED_QUERY = """
MATCH (job:ResumeIngestJob {id: $job_id})
WHERE job.status = 'pending'
  AND job.active_claim_id IS NULL
WITH job, job.id AS discarded_job_id
DETACH DELETE job
RETURN discarded_job_id AS job_id
"""


_DISCARD_SUPERSEDED_QUERY = """
MATCH (person:Person)-[:HAS_RESUME_INGEST_JOB]->(job:ResumeIngestJob {
  id: $job_id
})
WHERE job.status = 'pending'
  AND job.person_id = person.id
  AND job.identity_epoch = coalesce(person.latest_resume_identity_epoch, 0)
  AND job.upload_order < person.latest_resume_upload_order
WITH job, job.id AS discarded_job_id
DETACH DELETE job
RETURN discarded_job_id AS job_id
"""


_PENDING_JOBS_QUERY = """
MATCH (person:Person)-[:HAS_RESUME_INGEST_JOB]->(job:ResumeIngestJob)
WHERE job.status = 'pending'
  AND person.id = job.person_id
  AND person.deleted_at IS NULL
RETURN job.id AS job_id,
       job.person_id AS person_id,
       job.identity_epoch AS identity_epoch,
       job.upload_order AS upload_order,
       job.resume_fingerprint AS resume_fingerprint,
       job.resume_text AS resume_text,
       job.filename AS filename,
       job.format AS format,
       job.active_attempt AS active_attempt,
       job.active_claim_id AS active_claim_id,
       toString(job.created_at) AS created_at,
       duration.inSeconds(job.created_at, datetime()).seconds AS age_seconds
ORDER BY job.created_at ASC
LIMIT $limit
"""


def logical_job_id(
    person_id: str,
    *,
    identity_epoch: int,
    upload_order: int,
    resume_fingerprint: str,
) -> str:
    """Return the non-reversible identity of one reserved resume document."""
    _validate_identity(
        person_id=person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )
    identity = json.dumps(
        [person_id, identity_epoch, upload_order, resume_fingerprint],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "resume-ingest-v1-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


async def persist(
    *,
    person_id: str,
    resume_text: str,
    upload_order: int,
    identity_epoch: int,
    resume_fingerprint: str,
    filename: str = "",
    fmt: str = "",
) -> dict[str, Any]:
    """Persist an extracted resume before its upload request returns HTTP 202.

    The person's durable ingestion guard closes the delete/reactivate race. The
    graph query also requires the exact current reservation, so a late upload
    cannot leave a recoverable payload for an order that has already lost.
    """
    _validate_identity(
        person_id=person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )
    if not isinstance(resume_text, str) or not resume_text:
        raise ValueError("resume ingest text must be non-empty")
    computed_fingerprint = hashlib.sha256(resume_text.encode("utf-8")).hexdigest()
    if computed_fingerprint != resume_fingerprint:
        raise ValueError("resume ingest fingerprint does not match extracted text")
    if not isinstance(filename, str) or not isinstance(fmt, str):
        raise ValueError("resume ingest file metadata must be text")

    job_id = logical_job_id(
        person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )

    from memory import semantic as semantic_memory

    async with semantic_memory.person_ingestion_guard(
        person_id,
        expected_identity_epoch=identity_epoch,
    ):
        rows = await run_write(
            _PERSIST_JOB_QUERY,
            {
                "job_id": job_id,
                "person_id": person_id,
                "identity_epoch": identity_epoch,
                "upload_order": upload_order,
                "resume_fingerprint": resume_fingerprint,
                "resume_text": resume_text,
                "filename": filename,
                "format": fmt,
            },
        )
    if not rows:
        raise ReservationNotCurrent(
            "resume ingest payload was not persisted for the current reservation"
        )
    row = rows[0]
    if row.get("job_id") != job_id:
        raise RuntimeError("resume ingest payload returned an invalid identity")
    return {
        "job_id": job_id,
        "person_id": person_id,
        "identity_epoch": identity_epoch,
        "upload_order": upload_order,
        "resume_fingerprint": resume_fingerprint,
        "status": "pending",
    }


async def bind_claim(
    source_job_id: str,
    *,
    admitted_job: dict[str, Any],
    replace_claim: bool,
) -> dict[str, Any] | None:
    """Bind the persisted payload to the exact random claim issued by Redis.

    Redis may coalesce an identical document submitted under a later reservation
    onto its first canonical order. In that case this transaction moves the
    durable payload to the admitted identity and deletes the non-canonical node.
    A newly admitted claim may replace an older one even if Redis eviction reset
    its attempt number; its cache-issued start time fences a late old binder.
    """
    if not isinstance(source_job_id, str) or not source_job_id:
        raise ValueError("resume ingest source job_id must be non-empty")
    if type(replace_claim) is not bool:
        raise ValueError("resume ingest replace_claim must be boolean")
    person_id = admitted_job.get("person_id")
    identity_epoch = admitted_job.get("identity_epoch")
    upload_order = admitted_job.get("upload_order")
    resume_fingerprint = admitted_job.get("resume_fingerprint")
    _validate_identity(
        person_id=person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )
    attempt = admitted_job.get("attempt")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("resume ingest admitted attempt must be positive")
    active_claim_id = admitted_job.get("claim_id")
    if not isinstance(active_claim_id, str) or not active_claim_id:
        raise ValueError("resume ingest admitted claim_id must be non-empty")
    claim_started_at_us = admitted_job.get("claim_started_at_us")
    if type(claim_started_at_us) is not int or claim_started_at_us < 1:
        raise ValueError("resume ingest admitted claim_started_at_us must be positive")
    job_id = logical_job_id(
        person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )
    rows = await run_write(
        _BIND_CLAIM_QUERY,
        {
            "source_job_id": source_job_id,
            "job_id": job_id,
            "person_id": person_id,
            "identity_epoch": identity_epoch,
            "upload_order": upload_order,
            "resume_fingerprint": resume_fingerprint,
            "attempt": attempt,
            "claim_id": active_claim_id,
            "claim_started_at_us": claim_started_at_us,
            "replace_claim": replace_claim,
        },
    )
    if (
        not rows
        or rows[0].get("job_id") != job_id
        or rows[0].get("claim_id") != active_claim_id
    ):
        return None
    row = rows[0]
    resume_text = row.get("resume_text")
    filename = row.get("filename")
    fmt = row.get("format")
    if not isinstance(resume_text, str) or not resume_text:
        raise RuntimeError("bound resume ingest payload is missing text")
    if hashlib.sha256(resume_text.encode("utf-8")).hexdigest() != resume_fingerprint:
        raise RuntimeError("bound resume ingest payload fingerprint is invalid")
    if not isinstance(filename, str) or not isinstance(fmt, str):
        raise RuntimeError("bound resume ingest file metadata is invalid")
    return {
        "job_id": job_id,
        "person_id": person_id,
        "identity_epoch": identity_epoch,
        "upload_order": upload_order,
        "resume_fingerprint": resume_fingerprint,
        "resume_text": resume_text,
        "filename": filename,
        "format": fmt,
        "attempt": attempt,
        "claim_id": active_claim_id,
        "should_launch": row.get("should_launch") is True,
    }


async def complete_if_claim(job_id: str, active_claim_id: str) -> bool:
    """Delete a payload only if the completing worker still owns its claim."""
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("resume ingest job_id must be non-empty")
    if not isinstance(active_claim_id, str) or not active_claim_id:
        raise ValueError("resume ingest claim_id must be non-empty")
    rows = await run_write(
        _COMPLETE_CLAIM_QUERY,
        {"job_id": job_id, "claim_id": active_claim_id},
    )
    return bool(rows and rows[0].get("job_id") == job_id)


async def discard_unclaimed(job_id: str) -> bool:
    """Remove a rejected persisted payload that never received a cache claim."""
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("resume ingest job_id must be non-empty")
    rows = await run_write(_DISCARD_UNCLAIMED_QUERY, {"job_id": job_id})
    return bool(rows and rows[0].get("job_id") == job_id)


async def discard_superseded(job_id: str) -> bool:
    """Remove a claimed payload only after the Person proves a newer order.

    Callers must additionally have an atomic cache rejection with reason
    ``older_upload``. The graph-side comparison prevents a forged or stale
    rejection from deleting the current reservation's recoverable payload.
    """
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("resume ingest job_id must be non-empty")
    rows = await run_write(_DISCARD_SUPERSEDED_QUERY, {"job_id": job_id})
    return bool(rows and rows[0].get("job_id") == job_id)


async def recover_pending(*, limit: int = _RECOVERY_BATCH_SIZE) -> dict[str, int]:
    """Claim and launch pending payloads left behind by interrupted processes."""
    if type(limit) is not int or not 1 <= limit <= _MAX_RECOVERY_BATCH_SIZE:
        raise ValueError(
            f"resume recovery limit must be between 1 and {_MAX_RECOVERY_BATCH_SIZE}"
        )

    rows = await run_query(_PENDING_JOBS_QUERY, {"limit": limit})
    stats = {
        "scanned": len(rows),
        "started": 0,
        "existing": 0,
        "rejected": 0,
        "cleaned": 0,
        "failed": 0,
    }
    from .. import cache

    for row in rows:
        try:
            job = _validated_pending_row(row)
            admission = await cache.claim_resume_job(
                job["person_id"],
                {
                    "status": "processing",
                    "filename": job["filename"],
                    "format": job["format"],
                    "extracted_chars": len(job["resume_text"]),
                    "upload_order": job["upload_order"],
                    "identity_epoch": job["identity_epoch"],
                    "resume_fingerprint": job["resume_fingerprint"],
                    "started_at": _utc_now_iso(),
                },
                retry=False,
                recover_stale=True,
            )
            action = admission.get("action")
            admitted_job = admission.get("job")
            if action == "rejected" or not isinstance(admitted_job, dict):
                if action == "rejected" and admission.get("reason") == "older_upload":
                    await discard_superseded(job["job_id"])
                else:
                    await discard_unclaimed(job["job_id"])
                stats["rejected"] += 1
                continue
            if action not in {"start", "existing"}:
                raise RuntimeError("resume claim returned an invalid action")

            # A freshly created node carrying no claim, under a terminal
            # cache result, is a live upload sitting between persist() and
            # bind_claim() - not debris left by a dead process. Job ids are
            # logical, so the node a live request just recreated has the very
            # id this scan is holding from its snapshot. Binding the terminal
            # claim onto it and then completing it DETACH DELETEs the node that
            # request is about to bind: its bind_claim finds nothing and the
            # upload fails with a 503 that succeeds on the next attempt, which
            # is the whole intermittent-failure signature. An age this sweep
            # cannot read is treated as live, because leaking a node is
            # recoverable and deleting someone's in-flight upload is not.
            if (
                row.get("active_claim_id") is None
                and admitted_job.get("status") in _TERMINAL_JOB_STATUSES
                and not _is_older_than_live_admission(row)
            ):
                stats["existing"] += 1
                continue

            bound_job = await bind_claim(
                job["job_id"],
                admitted_job={**admitted_job, "person_id": job["person_id"]},
                # Redis has already chosen the one live processing claim. A
                # scheduler that won that claim can die before binding it in
                # Neo4j; later replicas then see action=existing. Let the
                # cache-issued ordering token replace an older graph claim so
                # recovery takes one scan, not another full lease. A delayed
                # older binder still loses the numeric token comparison.
                replace_claim=admitted_job.get("status") == "processing",
            )
            if bound_job is None:
                stats["rejected"] += 1
                continue

            status = admitted_job.get("status")
            if status in _TERMINAL_JOB_STATUSES:
                stats["existing"] += 1
                if await complete_if_claim(
                    bound_job["job_id"],
                    bound_job["claim_id"],
                ):
                    stats["cleaned"] += 1
                continue
            if status != "processing":
                raise RuntimeError("resume claim returned an invalid status")

            if bound_job["should_launch"]:
                _launch_recovered_job(bound_job)
                stats["started"] += 1
            else:
                stats["existing"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the batch
            stats["failed"] += 1
            logger.warning(
                "resume_ingest_recovery_item_failed error_type=%s",
                type(exc).__name__,
            )
    return stats


async def run_scheduled_recovery() -> dict[str, int]:
    """Track the scheduler-owned scan so shutdown can cancel it before Neo4j."""
    task = asyncio.current_task()
    if task is None:
        return await recover_pending()
    _active_recovery_tasks.add(task)
    try:
        return await recover_pending()
    finally:
        _active_recovery_tasks.discard(task)


def _launch_recovered_job(
    job: dict[str, Any],
) -> None:
    task = asyncio.create_task(
        _invoke_resume_worker(job),
        name=f"resume-recovery-{job['job_id'][-12:]}",
    )
    _active_recovery_tasks.add(task)
    task.add_done_callback(_recovery_task_done)


def cancel_recovery_tasks() -> int:
    """Request cancellation without touching the durable pending payloads."""
    tasks = tuple(_active_recovery_tasks)
    for task in tasks:
        task.cancel()
    return len(tasks)


async def drain_recovery_tasks(*, timeout_seconds: float = 5.0) -> dict[str, int]:
    """Bound shutdown waiting for cancelled detached recovery workers."""
    if not isinstance(timeout_seconds, (int, float)) or timeout_seconds < 0:
        raise ValueError("resume recovery drain timeout must be non-negative")
    cancel_recovery_tasks()
    tasks = tuple(_active_recovery_tasks)
    if not tasks:
        # Let a just-cancelled APScheduler coroutine run its finally block before
        # the caller closes the shared Neo4j driver.
        await asyncio.sleep(0)
        return {"completed": 0, "pending": 0}
    done, pending = await asyncio.wait(tasks, timeout=float(timeout_seconds))
    # Done callbacks normally consume failures. Observe them here as well when
    # the callback has not had an event-loop turn yet.
    for task in done:
        if not task.cancelled():
            try:
                task.result()
            except Exception:
                pass
    return {"completed": len(done), "pending": len(pending)}


async def _invoke_resume_worker(
    job: dict[str, Any],
) -> None:
    # main imports the scheduler, so this import must remain inside execution.
    from ..main import _process_resume_upload

    await _process_resume_upload(
        person_id=job["person_id"],
        resume_text=job["resume_text"],
        upload_order=job["upload_order"],
        identity_epoch=job["identity_epoch"],
        filename=job["filename"],
        fmt=job["format"],
        attempt=job["attempt"],
        claim_id=job["claim_id"],
        durable_job_id=job["job_id"],
        durable_claim_id=job["claim_id"],
    )


def _recovery_task_done(task: asyncio.Task[None]) -> None:
    _active_recovery_tasks.discard(task)
    if task.cancelled():
        return
    try:
        task.result()
    except Exception as exc:  # noqa: BLE001 - detached task must be observed
        logger.error(
            "resume_ingest_recovery_worker_failed error_type=%s",
            type(exc).__name__,
        )


def _is_older_than_live_admission(row: dict[str, Any]) -> bool:
    """Is this scanned node old enough that no live request can still own it?"""
    age_seconds = row.get("age_seconds")
    if type(age_seconds) is not int:
        return False
    return age_seconds > _LIVE_ADMISSION_GRACE_SECONDS


def _validated_pending_row(row: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("resume recovery row must be an object")
    person_id = row.get("person_id")
    identity_epoch = row.get("identity_epoch")
    upload_order = row.get("upload_order")
    resume_fingerprint = row.get("resume_fingerprint")
    _validate_identity(
        person_id=person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )
    resume_text = row.get("resume_text")
    if not isinstance(resume_text, str) or not resume_text:
        raise ValueError("resume recovery payload is missing text")
    if hashlib.sha256(resume_text.encode("utf-8")).hexdigest() != resume_fingerprint:
        raise ValueError("resume recovery payload fingerprint is invalid")
    expected_job_id = logical_job_id(
        person_id,
        identity_epoch=identity_epoch,
        upload_order=upload_order,
        resume_fingerprint=resume_fingerprint,
    )
    if row.get("job_id") != expected_job_id:
        raise ValueError("resume recovery payload identity is invalid")
    filename = row.get("filename")
    fmt = row.get("format")
    if not isinstance(filename, str) or not isinstance(fmt, str):
        raise ValueError("resume recovery file metadata is invalid")
    return {
        "job_id": expected_job_id,
        "person_id": person_id,
        "identity_epoch": identity_epoch,
        "upload_order": upload_order,
        "resume_fingerprint": resume_fingerprint,
        "resume_text": resume_text,
        "filename": filename,
        "format": fmt,
    }


def _validate_identity(
    *,
    person_id: Any,
    identity_epoch: Any,
    upload_order: Any,
    resume_fingerprint: Any,
) -> None:
    if not isinstance(person_id, str) or not person_id:
        raise ValueError("resume ingest person_id must be non-empty")
    if type(identity_epoch) is not int or identity_epoch < 0:
        raise ValueError("resume ingest identity_epoch must be non-negative")
    if type(upload_order) is not int or upload_order < 1:
        raise ValueError("resume ingest upload_order must be positive")
    if not isinstance(resume_fingerprint, str) or not resume_fingerprint:
        raise ValueError("resume ingest fingerprint must be non-empty")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
