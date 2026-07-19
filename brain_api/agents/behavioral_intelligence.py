from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import asyncpg

def _normalize_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)


_PG_DSN = _normalize_dsn(os.environ.get(
    "POSTGRES_DSN",
    "postgresql://brain:brainsecret@postgres:5432/brain",
))


async def _fallback_consent_check(
    person_id: str,
    purpose: str,
    *,
    connection: asyncpg.Connection | None = None,
    lock: bool = False,
) -> bool:
    """Mirror the shared mediator when Career DNA is not in this image."""
    if lock and connection is None:
        raise ValueError("lock=True requires a transaction-bound connection")

    conn = connection or await asyncpg.connect(_PG_DSN)
    owns_connection = connection is None
    lock_clause = "FOR UPDATE" if lock else ""
    try:
        row = await conn.fetchrow(
            f"""
            SELECT granted, expires_at, revoked_at, scope
            FROM consent_records
            WHERE person_id = $1 AND purpose = $2
            ORDER BY granted_at DESC
            LIMIT 1
            {lock_clause}
            """,
            person_id,
            purpose,
        )
    finally:
        if owns_connection:
            await conn.close()

    if not row:
        raise ConsentDenied(
            f"No consent record for person={person_id} purpose={purpose}. "
            "User must explicitly grant consent before behavioral data can be accessed."
        )
    if row["revoked_at"] is not None:
        raise ConsentDenied(
            f"Consent revoked for person={person_id} purpose={purpose}."
        )
    if not row["granted"]:
        raise ConsentDenied(
            f"Consent explicitly denied for person={person_id} purpose={purpose}."
        )
    if row["expires_at"] and row["expires_at"] < datetime.now(timezone.utc):
        raise ConsentDenied(
            f"Consent expired for person={person_id} purpose={purpose} "
            f"(expired {row['expires_at'].isoformat()})."
        )
    return True


try:
    from career_dna_service.privacy.mediator import ConsentDenied, consent_check
except ModuleNotFoundError as exc:
    if not (exc.name or "").startswith("career_dna_service"):
        raise

    class ConsentDenied(Exception):
        """Fail-closed fallback for the independently packaged Brain image."""

    consent_check = _fallback_consent_check


from .base import BaseAgent
from .utils import parse_json_object
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

logger = logging.getLogger("brain_api.behavioral_intelligence")


SYSTEM = """You are the Behavioral Intelligence Agent for Job Genie's Brain.

You analyse behavioral signals from a person's Career DNA and interaction history to surface:
- Work style patterns (autonomous vs. collaborative, structured vs. flexible)
- Risk tolerance (career risk-taking vs. stability preference)
- Learning agility (how quickly they've adapted across domains)
- Motivation patterns (what moves them: impact, compensation, status, craft)
- Stress indicators (frequent short tenures, lateral moves under pressure)

You are a pattern-recognition engine, not a therapist. Stay grounded in observable career data.
Never make claims you cannot back with evidence from the career history.

Respond with JSON:
{
  "behavioral_profile": {
    "work_style": {"autonomy": 0.0-1.0, "collaboration": 0.0-1.0, "structure_preference": 0.0-1.0},
    "risk_tolerance": 0.0-1.0,
    "learning_agility": 0.0-1.0,
    "primary_motivators": ["motivator 1", "motivator 2"],
    "stress_signals": ["signal if any"]
  },
  "key_observations": ["observation 1", "observation 2"],
  "confidence": 0.0-1.0,
  "data_basis": "what career signals support these conclusions"
}
All scores 0.0-1.0. Low confidence if career data is thin."""


class BehavioralIntelligenceAgent(BaseAgent):
    name = "behavioral_intelligence"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        person_id = input.memory_handle.person_id
        params = input.parameters

        await consent_check(person_id, purpose="behavioral_profile")
        behavioral_data = await self._load_behavioral_memory(person_id)

        user_prompt = (
            f"Person ID: {person_id}\n"
            f"Career DNA: {params.get('career_dna_summary', 'not available')}\n\n"
            f"Existing behavioral signals: {json.dumps(behavioral_data, default=str)[:500]}\n\n"
            "Analyse the career history and behavioral signals. "
            "Infer work style, risk tolerance, and motivation patterns from observable career decisions. "
            "Be conservative — only assert what the data supports."
        )

        # Re-check at the inference boundary in case consent changed during the read.
        await consent_check(person_id, purpose="behavioral_profile")
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=1024)

        try:
            parsed = parse_json_object(text)
        except ValueError:
            parsed = {
                "behavioral_profile": {},
                "key_observations": [text[:300]],
                "confidence": 0.4,
                "data_basis": "parse failed",
            }

        confidence = float(parsed.get("confidence", 0.5))

        warnings: list[str] = []
        # Write back inferred attributes to behavioral memory if confidence sufficient.
        if confidence >= 0.6:
            await consent_check(person_id, purpose="behavioral_profile")
            persisted = await self._write_behavioral_memory(
                person_id,
                parsed.get("behavioral_profile", {}),
                confidence=confidence,
            )
            if not persisted:
                warnings.append(
                    "Behavioral profile was generated but could not be persisted."
                )

        citations = []
        if behavioral_data:
            citations.append(Citation(
                source="memory",
                reference="behavioral_memory",
                excerpt=f"{len(behavioral_data)} existing attributes",
            ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Behavioral analysis — {len(parsed.get('key_observations', []))} observations",
                output=parsed.get("behavioral_profile", {}),
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=self._cost(tokens),
            tokens=tokens,
            warnings=warnings,
        )

    async def _load_behavioral_memory(self, person_id: str) -> dict:
        try:
            conn = await asyncpg.connect(_PG_DSN)
            try:
                rows = await conn.fetch(
                    """
                    SELECT attribute_key, attribute_value, confidence
                    FROM behavioral_memory
                    WHERE person_id = $1
                    """,
                    person_id,
                )
                profile = {}
                for row in rows:
                    value = row["attribute_value"]
                    if isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except json.JSONDecodeError:
                            pass
                    profile[row["attribute_key"]] = {
                        "value": value,
                        "confidence": row["confidence"],
                    }
                return profile
            finally:
                await conn.close()
        except Exception:
            return {}

    async def _write_behavioral_memory(
        self,
        person_id: str,
        profile: dict,
        *,
        confidence: float = 0.6,
    ) -> bool:
        flat = {
            "risk_tolerance": profile.get("risk_tolerance"),
            "learning_agility": profile.get("learning_agility"),
            "autonomy": profile.get("work_style", {}).get("autonomy"),
            "collaboration": profile.get("work_style", {}).get("collaboration"),
        }
        try:
            conn = await asyncpg.connect(_PG_DSN)
            try:
                async with conn.transaction():
                    await consent_check(
                        person_id,
                        purpose="behavioral_profile",
                        connection=conn,
                        lock=True,
                    )
                    for attr, val in flat.items():
                        if val is not None:
                            await conn.execute(
                                """
                                INSERT INTO behavioral_memory
                                  (person_id, attribute_key, attribute_value, confidence, source)
                                VALUES ($1, $2, $3::jsonb, $4, 'behavioral_agent')
                                ON CONFLICT (person_id, attribute_key) DO UPDATE
                                SET attribute_value = EXCLUDED.attribute_value,
                                    confidence = EXCLUDED.confidence,
                                    source = EXCLUDED.source,
                                    observed_at = NOW()
                                WHERE EXCLUDED.confidence >= behavioral_memory.confidence
                                """,
                                person_id,
                                attr,
                                json.dumps(float(val)),
                                confidence,
                            )
            finally:
                await conn.close()
            return True
        except ConsentDenied:
            raise
        except Exception as exc:
            logger.warning(
                "Behavioral memory persistence failed; error_type=%s",
                type(exc).__name__,
            )
            return False
