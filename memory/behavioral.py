from __future__ import annotations

"""
Behavioral memory — inferred psychological traits, consent-gated.

Attributes stored here are derived from job interaction patterns, coaching
sessions, and quiz responses. They are NEVER shown directly to the user —
they inform Brain agent recommendations only.

Attribute keys:
  risk_tolerance          0.0–1.0  (0=risk-averse, 1=risk-seeker)
  work_style_autonomy     0.0–1.0  (0=team-dependent, 1=fully autonomous)
  learning_agility        0.0–1.0
  collaboration_pref      0.0–1.0  (0=solo, 1=highly collaborative)
  salary_priority         0.0–1.0  (0=mission>money, 1=money>mission)
  growth_vs_stability     0.0–1.0  (0=stability, 1=growth)
"""

import json
import os
from datetime import datetime, timezone
from typing import Any

import asyncpg

def _normalize_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)


_DSN = _normalize_dsn(os.environ.get(
    "POSTGRES_DSN",
    f"postgresql://{os.environ.get('POSTGRES_USER','brain')}:{os.environ.get('POSTGRES_PASSWORD','brainsecret')}"
    f"@{os.environ.get('POSTGRES_HOST','brain_postgres')}:{os.environ.get('POSTGRES_PORT','5432')}"
    f"/{os.environ.get('POSTGRES_DB','brain')}",
))


async def _conn() -> asyncpg.Connection:
    return await asyncpg.connect(_DSN)


async def _require_consent(
    conn: asyncpg.Connection,
    person_id: str,
    *,
    lock: bool = False,
) -> None:
    lock_clause = "FOR UPDATE" if lock else ""
    row = await conn.fetchrow(
        f"""
        SELECT granted, expires_at, revoked_at
        FROM consent_records
        WHERE person_id = $1 AND purpose = 'behavioral_profile'
        {lock_clause}
        """,
        person_id,
    )
    if (
        not row
        or not row["granted"]
        or row["revoked_at"] is not None
        or (row["expires_at"] and row["expires_at"] < datetime.now(timezone.utc))
    ):
        raise PermissionError(
            f"behavioral_profile consent not granted for person {person_id!r}"
        )


async def upsert_attribute(
    person_id: str,
    attribute_key: str,
    value: float,
    confidence: float,
    source: str,
) -> None:
    """
    Write a behavioral attribute. Blocks if consent not granted.
    Higher-confidence values win on conflict.
    """
    conn = await _conn()
    try:
        async with conn.transaction():
            await _require_consent(conn, person_id, lock=True)
            await conn.execute(
                """
                INSERT INTO behavioral_memory
                  (person_id, attribute_key, attribute_value, confidence, source)
                VALUES ($1, $2, $3::jsonb, $4, $5)
                ON CONFLICT (person_id, attribute_key)
                DO UPDATE SET
                  attribute_value = EXCLUDED.attribute_value,
                  confidence      = EXCLUDED.confidence,
                  source          = EXCLUDED.source,
                  observed_at     = NOW()
                WHERE EXCLUDED.confidence >= behavioral_memory.confidence
                """,
                person_id,
                attribute_key,
                json.dumps(value),
                confidence,
                source,
            )
    finally:
        await conn.close()


async def get_profile(person_id: str) -> dict[str, Any]:
    """Return full behavioral profile. Blocks if consent not granted."""
    conn = await _conn()
    try:
        await _require_consent(conn, person_id)
        rows = await conn.fetch(
            """
            SELECT attribute_key, attribute_value, confidence, source, observed_at
            FROM behavioral_memory
            WHERE person_id = $1
            ORDER BY attribute_key
            """,
            person_id,
        )
    finally:
        await conn.close()

    return {
        "person_id": person_id,
        "attributes": {
            r["attribute_key"]: {
                "value": json.loads(r["attribute_value"]),
                "confidence": r["confidence"],
                "source": r["source"],
                "observed_at": r["observed_at"].isoformat(),
            }
            for r in rows
        },
    }


async def get_attribute(person_id: str, attribute_key: str) -> dict[str, Any] | None:
    conn = await _conn()
    try:
        await _require_consent(conn, person_id)
        row = await conn.fetchrow(
            """
            SELECT attribute_value, confidence, source, observed_at
            FROM behavioral_memory
            WHERE person_id = $1 AND attribute_key = $2
            """,
            person_id,
            attribute_key,
        )
    finally:
        await conn.close()

    if not row:
        return None
    return {
        "value": json.loads(row["attribute_value"]),
        "confidence": row["confidence"],
        "source": row["source"],
        "observed_at": row["observed_at"].isoformat(),
    }


async def grant_consent(person_id: str, source: str = "onboarding") -> None:
    """Grant behavioral_profile consent from an explicit user-facing flow."""
    conn = await _conn()
    try:
        await conn.execute(
            """
            INSERT INTO consent_records (person_id, purpose, granted, granted_at, source)
            VALUES ($1, 'behavioral_profile', TRUE, NOW(), $2)
            ON CONFLICT (person_id, purpose)
              DO UPDATE SET
                granted    = TRUE,
                granted_at = NOW(),
                revoked_at = NULL,
                expires_at = NULL,
                source     = EXCLUDED.source
            """,
            person_id,
            source,
        )
    finally:
        await conn.close()


async def revoke_consent(person_id: str) -> None:
    conn = await _conn()
    try:
        await conn.execute(
            """
            UPDATE consent_records
            SET granted = FALSE, revoked_at = NOW()
            WHERE person_id = $1 AND purpose = 'behavioral_profile'
            """,
            person_id,
        )
    finally:
        await conn.close()


async def get_consent_status(person_id: str) -> bool:
    conn = await _conn()
    try:
        row = await conn.fetchrow(
            """
            SELECT granted, expires_at, revoked_at
            FROM consent_records
            WHERE person_id = $1 AND purpose = 'behavioral_profile'
            """,
            person_id,
        )
    finally:
        await conn.close()
    return bool(
        row
        and row["granted"]
        and row["revoked_at"] is None
        and (
            row["expires_at"] is None
            or row["expires_at"] >= datetime.now(timezone.utc)
        )
    )
