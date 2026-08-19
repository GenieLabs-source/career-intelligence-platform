from __future__ import annotations

import os

import asyncpg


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
