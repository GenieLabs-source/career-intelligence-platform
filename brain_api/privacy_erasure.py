from __future__ import annotations

import hashlib


def person_erasure_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def person_erasure_lock_id(person_id: str) -> int:
    digest = hashlib.sha256(f"privacy-erasure:{person_id}".encode()).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


async def person_write_allowed(connection, person_id: str) -> bool:
    """Serialize with account deletion and reject writes after its tombstone."""
    await connection.execute(
        "SELECT pg_advisory_xact_lock($1)",
        person_erasure_lock_id(person_id),
    )
    erased = await connection.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
            FROM privacy_erasure_tombstones
            WHERE subject_id_hash = $1
        )
        """,
        person_erasure_hash(person_id),
    )
    return not bool(erased)


async def person_is_erased(person_id: str) -> bool:
    from .coaching.db import connect

    connection = await connect()
    try:
        return bool(
            await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM privacy_erasure_tombstones
                    WHERE subject_id_hash = $1
                )
                """,
                person_erasure_hash(person_id),
            )
        )
    finally:
        await connection.close()
