from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from neo4j import AsyncGraphDatabase, AsyncDriver


_driver: AsyncDriver | None = None


def get_driver() -> AsyncDriver:
    global _driver
    if _driver is None:
        _driver = AsyncGraphDatabase.driver(
            os.environ["NEO4J_URI"],
            auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
            connection_timeout=3,
            max_transaction_retry_time=2,
        )
    return _driver


async def close_driver():
    global _driver
    if _driver:
        await _driver.close()
        _driver = None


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
