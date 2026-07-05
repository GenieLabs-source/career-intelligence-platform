from __future__ import annotations

"""
Behavioral pipeline — ingests behavioral signals and writes to behavioral_memory.

All writes are consent-gated. Consent is checked before any data is touched.
Signals come from: session interactions, explicit user self-assessment, inferred
patterns from career history. Each attribute is stored with source and confidence.
"""

import json
import os
from datetime import datetime, timezone
from typing import Any

import asyncpg
from anthropic import AsyncAnthropic

from ..privacy.mediator import consent_check, ConsentDenied

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# Attributes we track — each is a float 0–1 or a label
_BEHAVIORAL_SCHEMA = {
    "work_style": ["deep_focus", "collaborative", "async_first", "synchronous_preferred"],
    "risk_tolerance": ["conservative", "moderate", "aggressive"],
    "learning_agility": float,   # 0.0–1.0
    "motivators": list,          # ["autonomy", "impact", "compensation", "growth", "stability"]
    "collaboration_preference": ["solo", "small_team", "large_org"],
    "decision_style": ["data_driven", "intuitive", "consensus_seeking"],
}


def _dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    return (
        f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'postgres')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ['POSTGRES_DB']}"
    )


async def ingest_behavioral_signal(
    person_id: str,
    signal_type: str,
    signal_data: dict[str, Any],
    source: str = "session_inference",
) -> dict[str, Any]:
    """
    Ingest a behavioral signal, gate on consent, run inference, write results.

    signal_type: "session_interaction" | "self_assessment" | "career_history"
    signal_data: raw signal payload
    source: where this signal came from (for audit trail)
    """
    # Consent gate — hard block if not granted
    await consent_check(person_id, purpose="behavioral_profile")

    # Infer behavioral attributes from signal
    inferred = await _infer_attributes(signal_type, signal_data, person_id)

    # Write to behavioral_memory
    written = []
    conn = await asyncpg.connect(_dsn())
    try:
        for attr_key, attr_value in inferred.items():
            confidence = attr_value.get("confidence", 0.0)
            if confidence < 0.6:
                continue  # Below write threshold

            await conn.execute(
                """
                INSERT INTO behavioral_memory
                  (person_id, attribute_key, attribute_value, confidence, source, observed_at)
                VALUES ($1, $2, $3, $4, $5, now())
                ON CONFLICT (person_id, attribute_key)
                DO UPDATE SET
                  attribute_value = EXCLUDED.attribute_value,
                  confidence = EXCLUDED.confidence,
                  source = EXCLUDED.source,
                  observed_at = now()
                WHERE EXCLUDED.confidence >= behavioral_memory.confidence
                """,
                person_id,
                attr_key,
                json.dumps(attr_value.get("value")),
                confidence,
                source,
            )
            written.append(attr_key)
    finally:
        await conn.close()

    return {
        "status": "ok",
        "person_id": person_id,
        "attributes_written": written,
        "attributes_inferred": len(inferred),
        "skipped_low_confidence": len(inferred) - len(written),
    }


async def read_behavioral_profile(person_id: str) -> dict[str, Any]:
    """
    Read full behavioral profile for a person.
    Consent-gated — raises ConsentDenied if not granted.
    """
    await consent_check(person_id, purpose="behavioral_profile")

    conn = await asyncpg.connect(_dsn())
    try:
        rows = await conn.fetch(
            """
            SELECT attribute_key, attribute_value, confidence, source, observed_at
            FROM behavioral_memory
            WHERE person_id = $1
            ORDER BY confidence DESC
            """,
            person_id,
        )
    finally:
        await conn.close()

    profile: dict[str, Any] = {}
    for row in rows:
        try:
            value = json.loads(row["attribute_value"])
        except (json.JSONDecodeError, TypeError):
            value = row["attribute_value"]
        profile[row["attribute_key"]] = {
            "value": value,
            "confidence": float(row["confidence"] or 0),
            "source": row["source"],
            "observed_at": row["observed_at"].isoformat() if row["observed_at"] else None,
        }

    return {"person_id": person_id, "profile": profile, "attribute_count": len(profile)}


async def _infer_attributes(
    signal_type: str,
    signal_data: dict[str, Any],
    person_id: str,
) -> dict[str, dict]:
    """Use Haiku to infer behavioral attributes from the signal."""
    system = (
        "You analyze career signals and infer behavioral attributes.\n"
        "Return JSON with keys matching any of: work_style, risk_tolerance, "
        "learning_agility, motivators, collaboration_preference, decision_style.\n"
        "For each attribute inferred, return: {\"value\": ..., \"confidence\": 0.0-1.0}.\n"
        "Only include attributes you can infer with confidence >= 0.55 from the signal.\n"
        "Be conservative — fewer high-confidence attributes beats many uncertain ones."
    )

    try:
        msg = await _client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system=system,
            messages=[{
                "role": "user",
                "content": (
                    f"Signal type: {signal_type}\n"
                    f"Signal data: {json.dumps(signal_data, default=str)[:800]}"
                ),
            }],
        )
        text = msg.content[0].text.strip()
        # Extract JSON from response
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            return json.loads(text[start:end])
    except Exception:
        pass

    return {}
