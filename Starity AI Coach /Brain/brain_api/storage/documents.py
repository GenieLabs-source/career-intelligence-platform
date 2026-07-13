from __future__ import annotations

import uuid

from ..coaching.db import connect

VALID_KINDS = {"resume", "evidence", "audio"}


def make_key(person_id: str, kind: str, filename: str) -> str:
    safe = "".join(c for c in filename if c.isalnum() or c in "._-") or "file"
    return f"{kind}/{person_id}/{uuid.uuid4()}/{safe}"


async def create_document(*, person_id: str, kind: str, filename: str,
                          content_type: str, storage_key: str) -> str:
    conn = await connect()
    try:
        row = await conn.fetchrow(
            """
            INSERT INTO documents (person_id, kind, filename, content_type, storage_key, status)
            VALUES ($1,$2,$3,$4,$5,'pending') RETURNING id
            """,
            person_id, kind, filename, content_type, storage_key,
        )
        return str(row["id"])
    finally:
        await conn.close()


async def confirm_document(doc_id: str, *, size: int | None = None) -> None:
    conn = await connect()
    try:
        await conn.execute(
            "UPDATE documents SET status='stored', size=$2, updated_at=now() WHERE id=$1",
            uuid.UUID(doc_id), size,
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
