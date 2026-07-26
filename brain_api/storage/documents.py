from __future__ import annotations

import hashlib
import uuid

from ..coaching.db import connect

VALID_KINDS = {"resume", "evidence", "audio"}
_CREATE_ERASURE_TOMBSTONES_SQL = """
    CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones (
        subject_id_hash TEXT PRIMARY KEY,
        erased_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""
_ACQUIRE_ERASURE_LOCK_SQL = """
    WITH primary_lock AS MATERIALIZED (
      SELECT pg_advisory_xact_lock($1)
    ), semantic_lock AS MATERIALIZED (
      SELECT pg_advisory_xact_lock(
        hashtextextended('privacy-erasure-semantic:' || $2, 0)
      )
      FROM primary_lock
    )
    SELECT 1 FROM semantic_lock
"""


class DocumentWriteBlocked(RuntimeError):
    pass


def _erasure_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def _erasure_lock_id(person_id: str) -> int:
    digest = hashlib.sha256(f"privacy-erasure:{person_id}".encode()).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


async def _lock_writable_person(conn, person_id: str) -> None:
    await conn.execute(_CREATE_ERASURE_TOMBSTONES_SQL)
    await conn.execute(
        _ACQUIRE_ERASURE_LOCK_SQL,
        _erasure_lock_id(person_id),
        person_id,
    )
    erased = await conn.fetchval(
        """
        SELECT EXISTS (
          SELECT 1
          FROM privacy_erasure_tombstones
          WHERE subject_id_hash=$1
        )
        """,
        _erasure_hash(person_id),
    )
    if erased:
        raise DocumentWriteBlocked("document writes are disabled for an erased person")


def make_key(person_id: str, kind: str, filename: str) -> str:
    safe = "".join(c for c in filename if c.isalnum() or c in "._-") or "file"
    return f"{kind}/{person_id}/{uuid.uuid4()}/{safe}"


async def create_document(*, person_id: str, kind: str, filename: str,
                          content_type: str, storage_key: str) -> str:
    conn = await connect()
    try:
        async with conn.transaction():
            await _lock_writable_person(conn, person_id)
            row = await conn.fetchrow(
                """
                INSERT INTO documents
                  (person_id, kind, filename, content_type, storage_key, status)
                VALUES ($1,$2,$3,$4,$5,'pending') RETURNING id
                """,
                person_id, kind, filename, content_type, storage_key,
            )
        return str(row["id"])
    finally:
        await conn.close()


async def confirm_document(
    doc_id: str,
    *,
    person_id: str,
    size: int | None = None,
) -> None:
    conn = await connect()
    try:
        async with conn.transaction():
            await _lock_writable_person(conn, person_id)
            await conn.execute(
                """
                UPDATE documents
                SET status='stored', size=$2, updated_at=now()
                WHERE id=$1 AND person_id=$3
                """,
                uuid.UUID(doc_id),
                size,
                person_id,
            )
    finally:
        await conn.close()


async def get_document(doc_id: str) -> dict | None:
    conn = await connect()
    try:
        row = await conn.fetchrow(
            "SELECT id, person_id, kind, filename, content_type, storage_key, status "
            "FROM documents WHERE id=$1", uuid.UUID(doc_id),
        )
        return dict(row) | {"id": str(row["id"])} if row else None
    finally:
        await conn.close()


async def list_documents(person_id: str, kind: str | None = None) -> list[dict]:
    conn = await connect()
    try:
        if kind:
            rows = await conn.fetch(
                "SELECT id, kind, filename, content_type, status, created_at FROM documents "
                "WHERE person_id=$1 AND kind=$2 ORDER BY created_at DESC", person_id, kind)
        else:
            rows = await conn.fetch(
                "SELECT id, kind, filename, content_type, status, created_at FROM documents "
                "WHERE person_id=$1 ORDER BY created_at DESC", person_id)
        return [{"id": str(r["id"]), "kind": r["kind"], "filename": r["filename"],
                 "content_type": r["content_type"], "status": r["status"],
                 "created_at": r["created_at"].isoformat()} for r in rows]
    finally:
        await conn.close()


async def delete_document(doc_id: str) -> str | None:
    """Delete the row, return the storage_key so the caller can remove the blob."""
    conn = await connect()
    try:
        row = await conn.fetchrow(
            "DELETE FROM documents WHERE id=$1 RETURNING storage_key", uuid.UUID(doc_id))
        return row["storage_key"] if row else None
    finally:
        await conn.close()


def person_storage_prefixes(person_id: str) -> list[str]:
    return [f"{kind}/{person_id}/" for kind in sorted(VALID_KINDS)]
