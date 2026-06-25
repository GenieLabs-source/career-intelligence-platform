from __future__ import annotations

import os
from typing import Any

import httpx

from .graph.neo4j_client import run_write, run_query

_OPENAI_KEY = os.environ.get("OPENAI_API_KEY", "")
_OPENAI_URL = "https://api.openai.com/v1/embeddings"
_MODEL = "text-embedding-3-large"
_DIMS = 1536


async def embed_text(text: str) -> list[float] | None:
    """Call OpenAI text-embedding-3-large. Returns None if key not set."""
    if not _OPENAI_KEY or _OPENAI_KEY.startswith("placeholder"):
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                _OPENAI_URL,
                headers={"Authorization": f"Bearer {_OPENAI_KEY}"},
                json={"model": _MODEL, "input": text[:8000], "dimensions": _DIMS},
            )
            resp.raise_for_status()
            return resp.json()["data"][0]["embedding"]
    except Exception:
        return None


async def embed_role(role_id: str, title: str) -> bool:
    """Generate and store embedding for a Role node."""
    vec = await embed_text(title)
    if vec is None:
        return False
    await run_write(
        "MATCH (r:Role {id: $id}) SET r.title_embedding = $vec",
        {"id": role_id, "vec": vec},
    )
    return True


async def embed_skill(canonical_id: str, name: str) -> bool:
    """Generate and store embedding for a Skill node."""
    vec = await embed_text(name)
    if vec is None:
        return False
    await run_write(
        "MATCH (s:Skill {canonical_id: $id}) SET s.embedding = $vec",
        {"id": canonical_id, "vec": vec},
    )
    return True


async def embed_person(person_id: str, summary_text: str) -> bool:
    """Generate and store embedding for a Person node from their career summary."""
    vec = await embed_text(summary_text)
    if vec is None:
        return False
    await run_write(
        "MATCH (p:Person {id: $id}) SET p.embedding = $vec",
        {"id": person_id, "vec": vec},
    )
    return True


async def backfill_role_embeddings(limit: int = 100) -> dict[str, int]:
    """Backfill embeddings for Role nodes that don't have one yet."""
    rows = await run_query(
        """
        MATCH (r:Role)
        WHERE r.title_embedding IS NULL AND r.title_canonical IS NOT NULL
        RETURN r.id AS id, r.title_canonical AS title
        LIMIT $limit
        """,
        {"limit": limit},
    )
    done = 0
    failed = 0
    for row in rows:
        ok = await embed_role(row["id"], row["title"])
        if ok:
            done += 1
        else:
            failed += 1
    return {"embedded": done, "failed": failed, "total_attempted": len(rows)}
