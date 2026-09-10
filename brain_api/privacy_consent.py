from __future__ import annotations

import json

from .coaching.db import connect

# Purposes a user can consent to (extend as needed).
CONSENT_PURPOSES = {
    "behavioral_profile",   # inferring psychology/work-style
    "whatsapp_followup",    # proactive WhatsApp messages
    "data_processing",      # core coaching (store transcripts, build Career DNA)
    "marketing",            # optional comms
}


async def set_consent(*, person_id: str, purpose: str, granted: bool,
                      scope: list | None = None, source: str = "user") -> dict:
    conn = await connect()
    try:
        await conn.execute(
            """
            INSERT INTO consent_records (person_id, purpose, granted, scope, granted_at, revoked_at, source)
            VALUES ($1,$2,$3,$4, CASE WHEN $3 THEN now() END, CASE WHEN NOT $3 THEN now() END, $5)
            ON CONFLICT (person_id, purpose) DO UPDATE SET
              granted=$3, scope=$4,
              granted_at=CASE WHEN $3 THEN now() ELSE consent_records.granted_at END,
              revoked_at=CASE WHEN NOT $3 THEN now() ELSE NULL END,
              source=$5
            """,
            person_id, purpose, granted, json.dumps(scope or []), source,
        )
        return {"purpose": purpose, "granted": granted}
    finally:
        await conn.close()


async def get_consents(person_id: str) -> dict:
    try:
        conn = await connect()
    except Exception:
        return {"person_id": person_id, "consents": {}}
    try:
        rows = await conn.fetch(
            "SELECT purpose, granted, granted_at, revoked_at FROM consent_records WHERE person_id=$1",
            person_id,
        )
        return {"person_id": person_id, "consents": {
            r["purpose"]: {"granted": r["granted"],
                           "granted_at": r["granted_at"].isoformat() if r["granted_at"] else None,
                           "revoked_at": r["revoked_at"].isoformat() if r["revoked_at"] else None}
            for r in rows}}
    finally:
        await conn.close()


async def has_consent(person_id: str, purpose: str) -> bool:
    try:
        conn = await connect()
    except Exception:
        return False
    try:
        row = await conn.fetchrow(
            "SELECT granted FROM consent_records WHERE person_id=$1 AND purpose=$2",
            person_id, purpose,
        )
        return bool(row and row["granted"])
    finally:
        await conn.close()


# ── GDPR: delete everything for a person across all Postgres stores ────────────
_PERSON_TABLES = [
    "episodic_memory", "semantic_memory", "behavioral_memory", "coaching_plans",
    "coaching_request_results",
    "followup_preferences", "followup_outbox", "whatsapp_template_outbox",
    "consent_records", "subscriptions",
    "documents", "usage_events", "event_log",
]


async def delete_person_data(person_id: str) -> dict:
    """
    Cascade-delete all Postgres data for a person. Returns rows removed per table.
    (Files in R2, Neo4j graph, and Redis keys are handled by the caller/endpoint.)
    """
    conn = await connect()
    removed: dict[str, int] = {}
    try:
        for table in _PERSON_TABLES:
            try:
                res = await conn.execute(f"DELETE FROM {table} WHERE person_id=$1", person_id)
                removed[table] = int(res.split()[-1]) if res.startswith("DELETE") else 0
            except Exception:
                removed[table] = -1  # table may not exist / error — best-effort
        return removed
    finally:
        await conn.close()
