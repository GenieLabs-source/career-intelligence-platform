from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from neo4j import AsyncGraphDatabase, AsyncDriver


_driver: AsyncDriver | None = None
_SCHEMA_NAME_PATTERN = re.compile(
    r"CREATE\s+(?:VECTOR\s+)?(?:CONSTRAINT|INDEX)\s+([A-Za-z0-9_]+)",
    re.IGNORECASE,
)
_VECTOR_DIMENSIONS_TOKEN = "{{NEO4J_VECTOR_DIMENSIONS}}"
_VECTOR_INDEX_PATTERN = re.compile(
    r"CREATE\s+VECTOR\s+INDEX\s+([A-Za-z0-9_]+).*?"
    r"`vector\.dimensions`\s*:\s*(\d+)",
    re.IGNORECASE | re.DOTALL,
)


def get_driver() -> AsyncDriver:
    global _driver
    if _driver is None:
        _driver = AsyncGraphDatabase.driver(
            os.environ["NEO4J_URI"],
            auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
            connection_timeout=3,
            # A whole profile is one managed transaction that SETs shared
            # Skill and Employer nodes; two uploads sharing "Python" can
            # deadlock and Neo4j aborts one as a TransientError. The driver
            # retries those with back-off starting near 1s, so 2s bought a
            # single retry while the other batch was still running, and the
            # paid extraction was lost with the write. 15s is inside the 60s
            # request budget and covers an Aura connection reset as well.
            max_transaction_retry_time=15,
            # AuraDB drops idle connections — a free instance pausing kills every
            # pooled one. verify_connectivity() opens a fresh connection and
            # succeeds, so readiness reported the graph as healthy while real
            # queries failed with "Failed to read from defunct connection" and
            # "Unable to retrieve routing information". Recycle connections well
            # inside that window and ping any that have been idle before reuse.
            max_connection_lifetime=300,
            liveness_check_timeout=30,
        )
    return _driver


async def close_driver():
    global _driver
    if _driver:
        await _driver.close()
        _driver = None


async def reset_driver() -> None:
    """Drop the cached driver so the next get_driver() builds a fresh one.

    The driver is a module-level singleton that caches its routing table. If it
    is constructed while the database is unreachable — an AuraDB pause, say — it
    stays broken after the database returns, because nothing rebuilds it. The
    process then reports the graph as down while the database answers queries
    normally. Closing may itself fail on a poisoned driver, so failures here are
    ignored: clearing the reference is what matters.
    """
    global _driver
    if _driver is not None:
        try:
            await _driver.close()
        except Exception:
            pass
        _driver = None


def _configured_vector_dimensions() -> int:
    raw = os.environ.get("NEO4J_VECTOR_DIMENSIONS", "1536")
    try:
        dimensions = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("NEO4J_VECTOR_DIMENSIONS must be an integer") from exc
    if dimensions < 1 or dimensions > 4096:
        raise RuntimeError("NEO4J_VECTOR_DIMENSIONS must be between 1 and 4096")
    return dimensions


def load_schema_statements(
    path: str | Path | None = None,
    *,
    vector_dimensions: int | None = None,
) -> list[str]:
    """Load the checked-in Neo4j schema as individual idempotent statements."""
    schema_path = Path(
        path
        or os.environ.get("NEO4J_SCHEMA_PATH")
        or Path(__file__).resolve().parents[2] / "infra" / "neo4j" / "init.cypher"
    )
    schema_text = schema_path.read_text(encoding="utf-8")
    dimensions = vector_dimensions or _configured_vector_dimensions()
    if dimensions < 1 or dimensions > 4096:
        raise RuntimeError("Neo4j vector dimensions must be between 1 and 4096")
    schema_text = schema_text.replace(_VECTOR_DIMENSIONS_TOKEN, str(dimensions))
    if _VECTOR_DIMENSIONS_TOKEN in schema_text:
        raise RuntimeError("Neo4j schema contains an unresolved vector-dimension token")
    without_comments = "\n".join(
        line for line in schema_text.splitlines()
        if not line.lstrip().startswith("//")
    )
    statements = [
        statement.strip()
        for statement in without_comments.split(";")
        if statement.strip()
    ]
    if not statements:
        raise RuntimeError(f"Neo4j schema file is empty: {schema_path}")
    return statements


async def _run_schema_statement(statement: str) -> None:
    driver = get_driver()
    async with driver.session() as session:
        result = await session.run(statement)
        await result.consume()


async def _reconcile_vector_index(statement: str) -> None:
    match = _VECTOR_INDEX_PATTERN.search(statement)
    if match is None:
        return
    name, expected_raw = match.groups()
    expected = int(expected_raw)
    rows = await run_query(
        """
        SHOW INDEXES YIELD name, type, options
        WHERE name = $name
        RETURN name, type, options
        """,
        {"name": name},
    )
    if not rows:
        return
    row = next((item for item in rows if item.get("name") == name), None)
    if row is None:
        return
    index_type = str(row.get("type") or "").upper()
    if index_type and index_type != "VECTOR":
        raise RuntimeError(f"Neo4j index '{name}' exists but is not a vector index")
    options = row.get("options")
    if not isinstance(options, dict):
        return
    index_config = options.get("indexConfig")
    if not isinstance(index_config, dict):
        return
    actual_raw = index_config.get("vector.dimensions")
    try:
        actual = int(actual_raw)
    except (TypeError, ValueError):
        return
    if actual != expected:
        await _run_schema_statement(f"DROP INDEX {name} IF EXISTS")


async def initialize_schema(path: str | Path | None = None) -> dict[str, list[str]]:
    """Apply and verify all constraints and indexes required by Career DNA."""
    statements = load_schema_statements(path)
    expected_constraints: set[str] = set()
    expected_indexes: set[str] = set()

    for statement in statements:
        match = _SCHEMA_NAME_PATTERN.search(statement)
        if match is None:
            raise RuntimeError("Neo4j schema contains an unnamed or unsupported statement")
        name = match.group(1)
        if re.search(r"CREATE\s+CONSTRAINT", statement, re.IGNORECASE):
            expected_constraints.add(name)
        else:
            expected_indexes.add(name)
        await _reconcile_vector_index(statement)
        await _run_schema_statement(statement)

    await _run_schema_statement("CALL db.awaitIndexes(60)")
    constraint_rows = await run_query("SHOW CONSTRAINTS YIELD name RETURN name")
    index_rows = await run_query("SHOW INDEXES YIELD name, state RETURN name, state")
    actual_constraints = {str(row["name"]) for row in constraint_rows}
    actual_indexes = {
        str(row["name"])
        for row in index_rows
        if str(row.get("state", "")).upper() == "ONLINE"
    }
    missing = sorted(
        (expected_constraints - actual_constraints)
        | (expected_indexes - actual_indexes)
    )
    if missing:
        raise RuntimeError(
            "Neo4j schema verification failed; missing objects: " + ", ".join(missing)
        )

    return {
        "constraints": sorted(expected_constraints),
        "indexes": sorted(expected_indexes),
    }


async def run_query(cypher: str, parameters: dict[str, Any] | None = None) -> list[dict]:
    driver = get_driver()
    async with driver.session() as session:
        result = await session.run(cypher, parameters or {})
        records = await result.data()
        return records


async def run_write(cypher: str, parameters: dict[str, Any] | None = None) -> list[dict]:
    driver = get_driver()
    async with driver.session() as session:
        async def _tx(tx):
            result = await tx.run(cypher, parameters or {})
            return await result.data()
        return await session.execute_write(_tx)


async def run_write_batch(
    statements: list[tuple[str, dict[str, Any] | None]],
) -> list[list[dict]]:
    """Run ordered Cypher statements in one atomic managed transaction."""
    if not statements:
        return []

    driver = get_driver()
    async with driver.session() as session:
        async def _tx(tx):
            records = []
            for cypher, parameters in statements:
                result = await tx.run(cypher, parameters or {})
                records.append(await result.data())
            return records

        return await session.execute_write(_tx)
