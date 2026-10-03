from __future__ import annotations

"""
Semantic memory — structured facts about a person's career intent.

Fact types used across the product:
  career_intent   — target_role, current_title, experience_years, career_goal
  skills          — individual skill entries with proficiency
  preference      — job_types, preferred_locations, work_style
  salary          — expectation, currency, basis (LPA/annual/monthly)
  constraint      — must_avoid, hard_requirements
"""

import hashlib
import json
import os
from contextlib import asynccontextmanager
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


_CREATE_ERASURE_TOMBSTONES_SQL = """
    CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones (
        subject_id_hash TEXT PRIMARY KEY,
        erased_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""

_CREATE_IDENTITY_EPOCHS_SQL = """
    CREATE TABLE IF NOT EXISTS privacy_identity_epochs (
        subject_id_hash TEXT PRIMARY KEY,
        identity_epoch BIGINT NOT NULL DEFAULT 0 CHECK (identity_epoch >= 0),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""

_SEMANTIC_ERASURE_LOCK_SQL = """
    SELECT pg_advisory_xact_lock(
        hashtextextended('privacy-erasure-semantic:' || $1, 0)
    )
"""


class PersonErasedError(RuntimeError):
    """A durable privacy tombstone forbids new writes for this identity."""


class PersonIdentitySupersededError(PersonErasedError):
    """The operation belongs to an identity epoch that has been deleted."""


def person_erasure_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def person_erasure_lock_id(person_id: str) -> int:
    digest = hashlib.sha256(f"privacy-erasure:{person_id}".encode()).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


# Migrations 008 and 017 create these tables; the statements here only cover a
# database that has not run them. They ran on every connection - and the
# resume status poll opens one every few seconds for each person waiting on an
# upload - so once they have succeeded in this process they are not repeated.
_schema_ensured = False


async def _conn() -> asyncpg.Connection:
    global _schema_ensured
    connection = await asyncpg.connect(_DSN)
    if _schema_ensured:
        return connection
    try:
        await connection.execute(_CREATE_ERASURE_TOMBSTONES_SQL)
        await connection.execute(_CREATE_IDENTITY_EPOCHS_SQL)
    except BaseException:
        await connection.close()
        raise
    _schema_ensured = True
    return connection


@asynccontextmanager
async def person_ingestion_guard(
    person_id: str,
    *,
    expected_identity_epoch: int | None = None,
):
    """Serialize ingestion and bind it to one durable identity generation.

    The tombstone blocks work while deletion is in progress.  The retained
    epoch also blocks work that began before deletion but did not reach this
    commit guard until after an explicit reactivation removed the tombstone.
    """

    connection = await _conn()
    try:
        async with connection.transaction():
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
            if erased:
                raise PersonErasedError("person has a durable erasure tombstone")
            current_epoch = await connection.fetchval(
                """
                SELECT identity_epoch
                FROM privacy_identity_epochs
                WHERE subject_id_hash = $1
                """,
                person_erasure_hash(person_id),
            )
            current_epoch = current_epoch if type(current_epoch) is int else 0
            if (
                expected_identity_epoch is not None
                and current_epoch != expected_identity_epoch
            ):
                raise PersonIdentitySupersededError(
                    "person identity changed while the operation was in flight"
                )
            yield current_epoch
    finally:
        await connection.close()


async def person_identity_epoch(person_id: str) -> int:
    """Return the active identity's durable generation under the write lock."""
    async with person_ingestion_guard(person_id) as identity_epoch:
        return identity_epoch


_UPSERT_FACT_SQL = """
    INSERT INTO semantic_memory
      (person_id, fact_type, fact_key, fact_value, confidence, source)
    SELECT $1, $2, $3, $4::jsonb, $5, $6
    WHERE NOT EXISTS (
        SELECT 1
        FROM privacy_erasure_tombstones
        WHERE subject_id_hash = $7
    )
    ON CONFLICT (person_id, fact_type, fact_key)
    DO UPDATE SET
      fact_value = CASE
        WHEN EXCLUDED.confidence >= semantic_memory.confidence
        THEN EXCLUDED.fact_value
        ELSE semantic_memory.fact_value END,
      confidence = GREATEST(EXCLUDED.confidence, semantic_memory.confidence),
      source = CASE
        WHEN EXCLUDED.confidence >= semantic_memory.confidence
        THEN EXCLUDED.source
        ELSE semantic_memory.source END,
      updated_at = NOW()
"""

_REPLACE_SOURCE_SQL = """
    WITH erasure_lock AS MATERIALIZED (
      SELECT pg_advisory_xact_lock(
        hashtextextended('privacy-erasure-semantic:' || $1, 0)
      )
    )
    DELETE FROM semantic_memory
    USING erasure_lock
    WHERE semantic_memory.person_id = $1
      AND semantic_memory.source = $2
"""


async def upsert_fact(
    person_id: str,
    fact_type: str,
    fact_key: str,
    fact_value: Any,
    confidence: float = 1.0,
    source: str | None = None,
) -> None:
    """
    Insert or update a structured fact. Higher-confidence values win on conflict.
    """
    conn = await _conn()
    try:
        async with conn.transaction():
            await conn.execute(_SEMANTIC_ERASURE_LOCK_SQL, person_id)
            await conn.execute(
                _UPSERT_FACT_SQL,
                person_id,
                fact_type,
                fact_key,
                json.dumps(fact_value),
                confidence,
                source,
                person_erasure_hash(person_id),
            )
    finally:
        await conn.close()


async def upsert_many(
    person_id: str,
    facts: list[dict],
    source: str,
    *,
    replace_source: bool = False,
) -> None:
    """Atomically upsert facts, optionally replacing the source's current snapshot."""
    records = [
        (
            person_id,
            fact["fact_type"],
            fact["fact_key"],
            json.dumps(fact["fact_value"]),
            fact.get("confidence", 1.0),
            source,
            person_erasure_hash(person_id),
        )
        for fact in facts
    ]
    conn = await _conn()
    try:
        async with conn.transaction():
            if replace_source:
                await conn.execute(
                    _REPLACE_SOURCE_SQL,
                    person_id,
                    source,
                )
            elif records:
                await conn.execute(_SEMANTIC_ERASURE_LOCK_SQL, person_id)
            if records:
                await conn.executemany(_UPSERT_FACT_SQL, records)
    finally:
        await conn.close()


async def get_facts(
    person_id: str,
    fact_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return all semantic facts for a person, optionally filtered by type."""
    conn = await _conn()
    try:
        if fact_type:
            rows = await conn.fetch(
                """
                SELECT fact_type, fact_key, fact_value, confidence, source, updated_at
                FROM semantic_memory
                WHERE person_id = $1 AND fact_type = $2
                ORDER BY fact_type, fact_key
                """,
                person_id,
                fact_type,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT fact_type, fact_key, fact_value, confidence, source, updated_at
                FROM semantic_memory
                WHERE person_id = $1
                ORDER BY fact_type, fact_key
                """,
                person_id,
            )
    finally:
        await conn.close()

    return [
        {
            "fact_type": r["fact_type"],
            "fact_key": r["fact_key"],
            "fact_value": json.loads(r["fact_value"]),
            "confidence": r["confidence"],
            "source": r["source"],
            "updated_at": r["updated_at"].isoformat(),
        }
        for r in rows
    ]


async def get_fact(
    person_id: str,
    fact_type: str,
    fact_key: str,
) -> Any | None:
    """Return the fact_value for a single fact, or None if not found."""
    conn = await _conn()
    try:
        row = await conn.fetchrow(
            """
            SELECT fact_value FROM semantic_memory
            WHERE person_id = $1 AND fact_type = $2 AND fact_key = $3
            """,
            person_id,
            fact_type,
            fact_key,
        )
    finally:
        await conn.close()
    return json.loads(row["fact_value"]) if row else None


async def delete_fact(person_id: str, fact_type: str, fact_key: str) -> None:
    conn = await _conn()
    try:
        await conn.execute(
            """
            DELETE FROM semantic_memory
            WHERE person_id = $1 AND fact_type = $2 AND fact_key = $3
            """,
            person_id,
            fact_type,
            fact_key,
        )
    finally:
        await conn.close()


async def get_career_dna(person_id: str) -> dict[str, Any]:
    """
    Build a career_dna dict from semantic memory — used by the job scoring
    and query builder so they always use the latest persisted profile,
    not just the onboarding snapshot.
    """
    facts = await get_facts(person_id)
    dna: dict[str, Any] = {"person_id": person_id}

    for f in facts:
        ft, fk, fv = f["fact_type"], f["fact_key"], f["fact_value"]
        if ft == "career_intent":
            dna[fk] = fv                          # target_role, current_title, experience_years
        elif ft == "skills":
            dna.setdefault("skills", []).append(fv if isinstance(fv, str) else fk)
        elif ft == "preference":
            if fk == "preferred_locations":
                dna["preferred_locations"] = fv if isinstance(fv, list) else [fv]
            elif fk == "job_types":
                dna["job_types"] = fv if isinstance(fv, list) else [fv]
            elif fk == "job_functions":
                dna["job_functions"] = fv if isinstance(fv, list) else [fv]
        elif ft == "salary":
            if fk == "expectation":
                dna["salary_expectation"] = str(fv)

    # Normalise key names so run_scrape.py can find them
    if "target_role" in dna and "target_title" not in dna:
        dna["target_title"] = dna["target_role"]
    if "skills" in dna:
        dna["core_skills"] = dna["skills"]

    return dna
