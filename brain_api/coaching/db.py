from __future__ import annotations

import hashlib
import os
from pathlib import Path

import asyncpg


_DEFAULT_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[2] / "infra" / "postgres" / "migrations"
)
_MIGRATION_LOCK_NAME = "starity_coaching_schema"


def _dsn() -> str:
    return (
        f"postgresql://{os.environ.get('POSTGRES_USER','brain')}:"
        f"{os.environ.get('POSTGRES_PASSWORD','brainsecret')}"
        f"@{os.environ.get('POSTGRES_HOST','postgres')}:"
        f"{os.environ.get('POSTGRES_PORT','5432')}/"
        f"{os.environ.get('POSTGRES_DB','brain')}"
    )


async def connect() -> asyncpg.Connection:
    return await asyncpg.connect(_dsn())


async def ensure_schema() -> None:
    """Apply each coach migration once and reject changes to applied migrations."""
    configured = os.environ.get("POSTGRES_MIGRATIONS_DIR", "").strip()
    migrations_dir = Path(configured) if configured else _DEFAULT_MIGRATIONS_DIR
    if not migrations_dir.is_dir():
        raise RuntimeError(f"Postgres migrations directory not found: {migrations_dir}")

    conn = await connect()
    lock_acquired = False
    try:
        await conn.execute(
            "SELECT pg_advisory_lock(hashtext($1))",
            _MIGRATION_LOCK_NAME,
        )
        lock_acquired = True

        async with conn.transaction():
            await conn.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    name TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )

        for migration in sorted(migrations_dir.glob("*.sql")):
            payload = migration.read_bytes()
            checksum = hashlib.sha256(payload).hexdigest()
            applied = await conn.fetchrow(
                "SELECT checksum FROM schema_migrations WHERE name = $1",
                migration.name,
            )

            if applied is not None:
                applied_checksum = applied["checksum"]
                if applied_checksum != checksum:
                    raise RuntimeError(
                        "Postgres migration checksum mismatch for "
                        f"{migration.name}: expected {applied_checksum}, "
                        f"found {checksum}"
                    )
                continue

            async with conn.transaction():
                await conn.execute(payload.decode("utf-8"))
                await conn.execute(
                    """
                    INSERT INTO schema_migrations (name, checksum)
                    VALUES ($1, $2)
                    """,
                    migration.name,
                    checksum,
                )
    finally:
        try:
            if lock_acquired:
                await conn.execute(
                    "SELECT pg_advisory_unlock(hashtext($1))",
                    _MIGRATION_LOCK_NAME,
                )
        finally:
            await conn.close()
