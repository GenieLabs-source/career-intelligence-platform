from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from ..coaching.db import connect
from .registry import get_storage


logger = logging.getLogger("brain_api.storage.deletion")
_task: asyncio.Task | None = None


def _subject_key(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def _job_key(person_id: str, operation_key: str) -> str:
    return hashlib.sha256(f"{person_id}:{operation_key}".encode()).hexdigest()


async def enqueue_final_sweep(
    *,
    person_id: str,
    prefixes: list[str],
    delay_seconds: int,
    operation_key: str = "account",
) -> None:
    not_before = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
    conn = await connect()
    try:
        await conn.execute(
            """
            INSERT INTO privacy_object_deletion_jobs
              (job_id, subject_id_hash, prefixes, not_before, status,
               attempts, last_error, updated_at)
            VALUES ($1,$2,$3::jsonb,$4,'pending',0,NULL,NOW())
            ON CONFLICT (job_id) DO UPDATE SET
              prefixes=EXCLUDED.prefixes,
              not_before=LEAST(
                privacy_object_deletion_jobs.not_before,
                EXCLUDED.not_before
              ),
              status='pending',
              last_error=NULL,
              updated_at=NOW()
            """,
            _job_key(person_id, operation_key),
            _subject_key(person_id),
            json.dumps(prefixes),
            not_before,
        )
    finally:
        await conn.close()


async def _claim_due_job() -> dict | None:
    conn = await connect()
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT job_id, prefixes, attempts
                FROM privacy_object_deletion_jobs
                WHERE
                  (status IN ('pending','retry') AND not_before <= NOW())
                  OR (status='processing' AND updated_at < NOW() - INTERVAL '10 minutes')
                ORDER BY not_before
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """
            )
            if not row:
                return None
            await conn.execute(
                """
                UPDATE privacy_object_deletion_jobs
                SET status='processing', attempts=attempts+1, updated_at=NOW()
                WHERE job_id=$1
                """,
                row["job_id"],
            )
            prefixes = row["prefixes"]
            if isinstance(prefixes, str):
                prefixes = json.loads(prefixes)
            return {
                "job_id": str(row["job_id"]),
                "prefixes": list(prefixes or []),
                "attempts": int(row["attempts"] or 0) + 1,
            }
    finally:
        await conn.close()


async def process_due_sweeps(*, limit: int = 20) -> int:
    completed = 0
    for _ in range(limit):
        job = await _claim_due_job()
        if not job:
            break
        try:
            storage = get_storage()
            if not storage.configured():
                raise RuntimeError("object storage is not configured")
            await asyncio.to_thread(
                storage.delete_prefixes,
                prefixes=job["prefixes"],
            )
        except Exception as exc:
            delay_minutes = min(60, 2 ** min(job["attempts"], 5))
            conn = await connect()
            try:
                await conn.execute(
                    """
                    UPDATE privacy_object_deletion_jobs
                    SET
                      status='retry',
                      not_before=NOW() + ($2 * INTERVAL '1 minute'),
                      last_error=$3,
                      updated_at=NOW()
                    WHERE job_id=$1
                    """,
                    job["job_id"],
                    delay_minutes,
                    type(exc).__name__,
                )
            finally:
                await conn.close()
            logger.warning(
                "Object deletion sweep failed job=%s error=%s",
                job["job_id"],
                type(exc).__name__,
            )
            continue

        conn = await connect()
        try:
            await conn.execute(
                "DELETE FROM privacy_object_deletion_jobs WHERE job_id=$1",
                job["job_id"],
            )
        finally:
            await conn.close()
        completed += 1
    return completed


async def _loop() -> None:
    interval = max(
        15,
        int(os.environ.get("OBJECT_DELETION_SWEEP_INTERVAL_SECONDS", "60")),
    )
    while True:
        try:
            await process_due_sweeps()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Object deletion scheduler failed error=%s",
                type(exc).__name__,
            )
        await asyncio.sleep(interval)


def start_scheduler() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop())
