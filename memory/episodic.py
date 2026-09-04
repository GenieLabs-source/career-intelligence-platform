from __future__ import annotations

"""
Episodic memory — append-only log of career events for a person.

Event types used across the product:
  resume_uploaded       — resume ingested and parsed
  onboarding_completed  — user finished onboarding (target role, locations, salary)
  job_viewed            — user clicked on a job card
  job_saved             — user bookmarked a job
  job_applied           — user clicked Apply Now
  job_dismissed         — user dismissed / not interested
  coach_session         — career coach interaction
  scrape_completed      — job pipeline ran and found N jobs
  brain_invoke          — any Brain API call (logged by brain_api/main.py)
"""

import json
import os
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
from .semantic import PersonErasedError, person_erasure_hash

def _normalize_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)


_DSN = _normalize_dsn(os.environ.get(
    "POSTGRES_DSN",
    f"postgresql://{os.environ.get('POSTGRES_USER','brain')}:{os.environ.get('POSTGRES_PASSWORD','brainsecret')}"
    f"@{os.environ.get('POSTGRES_HOST','brain_postgres')}:{os.environ.get('POSTGRES_PORT','5432')}"
    f"/{os.environ.get('POSTGRES_DB','brain')}",
))

_source_column_ready = False


class IdempotencyConflictError(ValueError):
    """A request key was replayed with a different user-authored payload."""


async def _close_quietly(connection: asyncpg.Connection) -> None:
    """A committed event remains authoritative if socket teardown fails."""
    try:
        await connection.close()
    except Exception:
        pass


def _canonical_json(value: Any) -> str:
    """Return a stable representation for payload equality checks."""
    if isinstance(value, str):
        value = json.loads(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


async def _conn() -> asyncpg.Connection:
    return await asyncpg.connect(_DSN)


async def _ensure_source_column(conn: asyncpg.Connection) -> None:
    global _source_column_ready
    if _source_column_ready:
        return
    await conn.execute("ALTER TABLE episodic_memory ADD COLUMN IF NOT EXISTS source TEXT")
    _source_column_ready = True


@asynccontextmanager
async def _transaction(conn: asyncpg.Connection):
    transaction_factory = getattr(conn, "transaction", None)
    if transaction_factory is None:
        yield
        return
    async with transaction_factory():
        yield


async def write_event(
    person_id: str,
    turn_type: str,
    content: dict[str, Any],
    session_id: str | None = None,
    surface: str = "web_app",
    trace_id: str | None = None,
    source: str | None = None,
    idempotency_key: str | None = None,
) -> str:
    """Append one career event, or return its existing UUID on keyed replay."""
    normalized_key = (
        idempotency_key.strip()
        if isinstance(idempotency_key, str)
        else ""
    )
    if idempotency_key is not None and not normalized_key:
        raise ValueError("idempotency_key must not be blank")
    if normalized_key and trace_id is not None and trace_id != normalized_key:
        raise ValueError(
            "trace_id must match idempotency_key when both are provided"
        )
    effective_trace_id = normalized_key or trace_id

    conn = await _conn()
    try:
        await _ensure_source_column(conn)
        async with _transaction(conn):
            if hasattr(conn, "transaction"):
                await conn.execute(
                    """
                    SELECT pg_advisory_xact_lock(
                        hashtextextended('privacy-erasure-semantic:' || $1, 0)
                    )
                    """,
                    person_id,
                )
            row_id = None
            if normalized_key:
                if hasattr(conn, "transaction"):
                    await conn.execute(
                        """
                        SELECT pg_advisory_xact_lock(
                            hashtextextended(
                                'episodic-idempotency:' || $1 || ':' || $2 || ':' || $3,
                                0
                            )
                        )
                        """,
                        person_id,
                        turn_type,
                        normalized_key,
                    )
                existing = await conn.fetchrow(
                    """
                    SELECT event.id::text AS id,
                           event.session_id,
                           event.surface,
                           event.content
                    FROM episodic_memory AS event
                    WHERE event.person_id = $1
                      AND event.turn_type = $2
                      AND event.source IS NOT DISTINCT FROM $3
                      AND event.trace_id = $4
                      AND NOT EXISTS (
                          SELECT 1
                          FROM privacy_erasure_tombstones
                          WHERE subject_id_hash = $5
                      )
                    ORDER BY event.occurred_at ASC
                    LIMIT 1
                    """,
                    person_id,
                    turn_type,
                    source,
                    normalized_key,
                    person_erasure_hash(person_id),
                )
                if existing is not None:
                    same_envelope = (
                        existing["session_id"] == session_id
                        and existing["surface"] == surface
                        and _canonical_json(existing["content"])
                        == _canonical_json(content)
                    )
                    if not same_envelope:
                        raise IdempotencyConflictError(
                            "idempotency_key was already used for different input"
                        )
                    row_id = str(existing["id"])
            if row_id is None:
                row_id = await conn.fetchval(
                    """
                    INSERT INTO episodic_memory
                      (person_id, session_id, surface, turn_type, content, trace_id, source)
                    SELECT $1, $2, $3, $4, $5::jsonb, $6, $8
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM privacy_erasure_tombstones
                        WHERE subject_id_hash = $7
                    )
                    RETURNING id::text
                    """,
                    person_id,
                    session_id,
                    surface,
                    turn_type,
                    json.dumps(content),
                    effective_trace_id,
                    person_erasure_hash(person_id),
                    source,
                )
    finally:
        await _close_quietly(conn)
    if row_id is None:
        raise PersonErasedError("person has a durable erasure tombstone")
    return row_id


async def get_recent_events(
    person_id: str,
    limit: int = 50,
    turn_type: str | None = None,
    surface: str | None = None,
) -> list[dict[str, Any]]:
    """Most recent events for a person, newest first."""
    conn = await _conn()
    try:
        await _ensure_source_column(conn)
        filters = ["person_id = $1"]
        args: list[Any] = [person_id]
        idx = 2
        if turn_type:
            filters.append(f"turn_type = ${idx}")
            args.append(turn_type)
            idx += 1
        if surface:
            filters.append(f"surface = ${idx}")
            args.append(surface)
            idx += 1
        args.append(limit)
        where = " AND ".join(filters)
        rows = await conn.fetch(
            f"""
            SELECT id::text, occurred_at, session_id, surface, turn_type, content, trace_id, source
            FROM episodic_memory
            WHERE {where}
            ORDER BY occurred_at DESC
            LIMIT ${idx}
            """,
            *args,
        )
    finally:
        await conn.close()

    return [
        {
            "id": r["id"],
            "occurred_at": r["occurred_at"].isoformat(),
            "session_id": r["session_id"],
            "surface": r["surface"],
            "turn_type": r["turn_type"],
            "content": json.loads(r["content"]),
            "trace_id": r["trace_id"],
            "source": r["source"],
        }
        for r in rows
    ]


async def get_session_events(
    person_id: str,
    session_id: str,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """All events for a specific session, chronological order."""
    conn = await _conn()
    try:
        await _ensure_source_column(conn)
        rows = await conn.fetch(
            """
            SELECT id::text, occurred_at, turn_type, content, trace_id, source
            FROM episodic_memory
            WHERE person_id = $1 AND session_id = $2
            ORDER BY occurred_at ASC
            LIMIT $3
            """,
            person_id,
            session_id,
            limit,
        )
    finally:
        await conn.close()

    return [
        {
            "id": r["id"],
            "occurred_at": r["occurred_at"].isoformat(),
            "turn_type": r["turn_type"],
            "content": json.loads(r["content"]),
            "trace_id": r["trace_id"],
            "source": r["source"],
        }
        for r in rows
    ]


async def get_job_interactions(person_id: str) -> dict[str, list[int]]:
    """Return sets of job_ids the person saved, applied to, and dismissed."""
    events = await get_recent_events(
        person_id, limit=500,
        turn_type=None,
    )
    saved, applied, dismissed = [], [], []
    for e in events:
        jid = e["content"].get("job_id")
        if not jid:
            continue
        if e["turn_type"] == "job_saved":
            saved.append(jid)
        elif e["turn_type"] == "job_applied":
            applied.append(jid)
        elif e["turn_type"] == "job_dismissed":
            dismissed.append(jid)
    return {"saved": saved, "applied": applied, "dismissed": dismissed}
