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
from typing import Any

import asyncpg

_DSN = os.environ.get(
    "POSTGRES_DSN",
    f"postgresql://{os.environ.get('POSTGRES_USER','brain')}:{os.environ.get('POSTGRES_PASSWORD','brainsecret')}"
    f"@{os.environ.get('POSTGRES_HOST','brain_postgres')}:5432/{os.environ.get('POSTGRES_DB','brain')}",
)


async def _conn() -> asyncpg.Connection:
    return await asyncpg.connect(_DSN)


async def write_event(
    person_id: str,
    turn_type: str,
    content: dict[str, Any],
    session_id: str | None = None,
    surface: str = "web_app",
    trace_id: str | None = None,
) -> str:
    """Append one career event. Returns the row UUID."""
    conn = await _conn()
    try:
        row_id = await conn.fetchval(
            """
            INSERT INTO episodic_memory
              (person_id, session_id, surface, turn_type, content, trace_id)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6)
            RETURNING id::text
            """,
            person_id,
            session_id,
            surface,
            turn_type,
            json.dumps(content),
            trace_id,
        )
    finally:
        await conn.close()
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
            SELECT id::text, occurred_at, session_id, surface, turn_type, content, trace_id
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
        rows = await conn.fetch(
            """
            SELECT id::text, occurred_at, turn_type, content, trace_id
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
