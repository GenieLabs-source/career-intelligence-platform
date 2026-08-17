from __future__ import annotations

import json

from .coaching.db import connect


async def record(*, person_id: str, operation: str, target_type: str = "",
                 target_id: str = "", new_value: dict | None = None,
                 source: str = "brain_api") -> None:
    """
    Append an immutable audit entry to `event_log`. Best-effort (never blocks the
    caller). Use for sensitive actions: payments, plan changes, file ops, consent,
    account deletion.
    """
    if not person_id or not operation:
        return
    try:
        conn = await connect()
    except Exception:
        return
    try:
        await conn.execute(
            """
            INSERT INTO event_log (person_id, operation, target_type, target_id, new_value, source)
            VALUES ($1,$2,$3,$4,$5,$6)
            """,
            person_id, operation, target_type, target_id,
            json.dumps(new_value, default=str) if new_value else None, source,
        )
    except Exception:
        pass
    finally:
        await conn.close()
