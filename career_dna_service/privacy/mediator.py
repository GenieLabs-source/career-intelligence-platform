from __future__ import annotations

"""
Privacy Mediator — consent gate for all behavioral data reads/writes.

Every read or write to behavioral_memory must pass through consent_check().
If consent is absent or expired, the operation is structurally blocked — not
logged and quietly swallowed, but raised so callers know why data is missing.
"""

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import asyncpg
from memory.semantic import PersonErasedError, person_erasure_hash

def _dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    return (
        f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'postgres')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ['POSTGRES_DB']}"
    )


class ConsentDenied(Exception):
    """Raised when behavioral data is requested without valid consent."""


@asynccontextmanager
async def _transaction(conn: asyncpg.Connection):
    transaction_factory = getattr(conn, "transaction", None)
    if transaction_factory is None:
        yield
        return
    async with transaction_factory():
        yield


async def _lock_person_write(
    conn: asyncpg.Connection,
    person_id: str,
) -> None:
    if hasattr(conn, "transaction"):
        await conn.execute(
            """
            SELECT pg_advisory_xact_lock(
                hashtextextended('privacy-erasure-semantic:' || $1, 0)
            )
            """,
            person_id,
        )


async def consent_check(
    person_id: str,
    purpose: str,
    *,
    connection: asyncpg.Connection | None = None,
    lock: bool = False,
) -> bool:
    """
    Returns True if the person has active consent for the given purpose.
    Raises ConsentDenied if consent is absent, revoked, denied, or expired.

    Persistence callers must pass their transaction's connection with lock=True.
    The row lock then serializes the consent decision with writes in that same
    transaction, so a concurrent revocation cannot slip between them.

    Purposes: behavioral_profile | retention_predict | mentor_session
    """
    if lock and connection is None:
        raise ValueError("lock=True requires a transaction-bound connection")

    conn = connection or await asyncpg.connect(_dsn())
    owns_connection = connection is None
    lock_clause = "FOR UPDATE" if lock else ""
    try:
        row = await conn.fetchrow(
            f"""
            SELECT granted, expires_at, revoked_at, scope
            FROM consent_records
            WHERE person_id = $1 AND purpose = $2
            ORDER BY granted_at DESC
            LIMIT 1
            {lock_clause}
            """,
            person_id,
            purpose,
        )
    finally:
        if owns_connection:
            await conn.close()

    if not row:
        raise ConsentDenied(
            f"No consent record for person={person_id} purpose={purpose}. "
            "User must explicitly grant consent before behavioral data can be accessed."
        )

    if row["revoked_at"] is not None:
        raise ConsentDenied(
            f"Consent revoked for person={person_id} purpose={purpose}."
        )

    if not row["granted"]:
        raise ConsentDenied(
            f"Consent explicitly denied for person={person_id} purpose={purpose}."
        )

    if row["expires_at"] and row["expires_at"] < datetime.now(timezone.utc):
        raise ConsentDenied(
            f"Consent expired for person={person_id} purpose={purpose} "
            f"(expired {row['expires_at'].isoformat()})."
        )

    return True


async def grant_consent(
    person_id: str,
    purpose: str,
    scope: list[str],
    expires_days: int = 365,
) -> dict[str, Any]:
    """
    Write a consent grant record. Called by the user-facing consent flow.
    scope: list of data categories consented to (e.g. ["work_style", "motivators"])
    """
    import json
    from datetime import timedelta

    expires_at = datetime.now(timezone.utc) + timedelta(days=expires_days)
    conn = await asyncpg.connect(_dsn())
    try:
        async with _transaction(conn):
            await _lock_person_write(conn, person_id)
            result = await conn.execute(
                """
                INSERT INTO consent_records
                  (person_id, purpose, granted, scope, granted_at, expires_at)
                SELECT $1, $2, true, $3, now(), $4
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM privacy_erasure_tombstones
                    WHERE subject_id_hash = $5
                )
                ON CONFLICT (person_id, purpose)
                DO UPDATE SET
                  granted=true,
                  scope=$3,
                  granted_at=now(),
                  expires_at=$4,
                  revoked_at=NULL
                """,
                person_id,
                purpose,
                json.dumps(scope),
                expires_at,
                person_erasure_hash(person_id),
            )
            if result == "INSERT 0 0":
                raise PersonErasedError("person has a durable erasure tombstone")
    finally:
        await conn.close()

    return {
        "status": "consent_granted",
        "person_id": person_id,
        "purpose": purpose,
        "scope": scope,
        "expires_at": expires_at.isoformat(),
    }


async def revoke_consent(person_id: str, purpose: str) -> dict[str, Any]:
    """Revoke consent. Behavioral data reads will be blocked from this point."""
    conn = await asyncpg.connect(_dsn())
    try:
        async with _transaction(conn):
            await _lock_person_write(conn, person_id)
            erased = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM privacy_erasure_tombstones
                    WHERE subject_id_hash = $1
                )
                """,
                person_erasure_hash(person_id),
            )
            if erased:
                raise PersonErasedError("person has a durable erasure tombstone")
            await conn.execute(
                """
                UPDATE consent_records
                SET granted = false, revoked_at = now()
                WHERE person_id = $1 AND purpose = $2
                """,
                person_id,
                purpose,
            )
    finally:
        await conn.close()

    return {"status": "consent_revoked", "person_id": person_id, "purpose": purpose}


async def list_consent(person_id: str) -> list[dict[str, Any]]:
    """Return all consent records for a person — used by the transparency dashboard."""
    conn = await asyncpg.connect(_dsn())
    try:
        rows = await conn.fetch(
            """
            SELECT purpose, granted, scope, granted_at, expires_at, revoked_at
            FROM consent_records
            WHERE person_id = $1
            ORDER BY granted_at DESC
            """,
            person_id,
        )
    finally:
        await conn.close()

    return [dict(r) for r in rows]
