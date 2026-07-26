from __future__ import annotations

import json

from .coaching.db import connect
from .privacy_erasure import person_write_allowed


async def record(*, person_id: str, operation: str, target_type: str = "",
                 target_id: str = "", new_value: dict | None = None,
                 source: str = "brain_api") -> bool:
    """
    Append an immutable audit entry to `event_log`. Best-effort (never blocks the
    caller). Use for sensitive actions: payments, plan changes, file ops, consent,
    account deletion. Returns False when persistence is unavailable or erasure
    has already established a write barrier for this person.
    """
    if not person_id or not operation:
        return False
    try:
        conn = await connect()
    except Exception:
        return False
    try:
        async with conn.transaction():
            if not await person_write_allowed(conn, person_id):
                return False
            await conn.execute(
                """
                INSERT INTO event_log (
                    person_id, operation, target_type, target_id, new_value, source
                )
                VALUES ($1,$2,$3,$4,$5,$6)
                """,
                person_id, operation, target_type, target_id,
                json.dumps(new_value, default=str) if new_value else None, source,
            )
            return True
    except Exception:
        return False
    finally:
        await conn.close()
