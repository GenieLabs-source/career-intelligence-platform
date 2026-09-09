from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager


class PersonIdentitySupersededError(RuntimeError):
    """A read or write crossed an account deletion/reactivation boundary."""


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


async def person_identity_epoch(person_id: str) -> int:
    """Read the retained identity generation and erasure state together."""
    from .coaching.db import connect

    connection = await connect()
    try:
        row = await connection.fetchrow(
            """
            SELECT
              COALESCE((
                SELECT identity_epoch
                FROM privacy_identity_epochs
                WHERE subject_id_hash = $1
              ), 0) AS identity_epoch,
              EXISTS (
                SELECT 1
                FROM privacy_erasure_tombstones
                WHERE subject_id_hash = $1
              ) AS erased
            """,
            person_erasure_hash(person_id),
        )
        if row is None or row["erased"] is True:
            raise PersonIdentitySupersededError(
                "person is erased or privacy state is unavailable"
            )
        value = row["identity_epoch"]
        if type(value) is not int or value < 0:
            raise PersonIdentitySupersededError("person identity epoch is invalid")
        return value
    finally:
        await connection.close()


async def require_person_identity_epoch(person_id: str, expected_epoch: int) -> None:
    """Reject ABA: active -> erased -> reactivated still changes the epoch."""
    if await person_identity_epoch(person_id) != expected_epoch:
        raise PersonIdentitySupersededError(
            "person identity changed while data was being prepared"
        )


@asynccontextmanager
async def person_identity_guard(person_id: str, expected_epoch: int):
    """Hold deletion's advisory lock around a cross-store cache write.

    A pre/post check alone has a crash window after Redis accepts a value. By
    holding the same transaction lock used by account deletion, either this
    write completes first and deletion's subsequent Redis sweep removes it, or
    deletion completes first and the epoch/tombstone check rejects the write.
    """
    from .coaching.db import connect

    connection = await connect()
    try:
        async with connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock($1)",
                person_erasure_lock_id(person_id),
            )
            row = await connection.fetchrow(
                """
                SELECT
                  COALESCE((
                    SELECT identity_epoch
                    FROM privacy_identity_epochs
                    WHERE subject_id_hash = $1
                  ), 0) AS identity_epoch,
                  EXISTS (
                    SELECT 1
                    FROM privacy_erasure_tombstones
                    WHERE subject_id_hash = $1
                  ) AS erased
                """,
                person_erasure_hash(person_id),
            )
            if (
                row is None
                or row["erased"] is True
                or type(row["identity_epoch"]) is not int
                or row["identity_epoch"] != expected_epoch
            ):
                raise PersonIdentitySupersededError(
                    "person identity changed before the cache write"
                )
            yield
    finally:
        await connection.close()
