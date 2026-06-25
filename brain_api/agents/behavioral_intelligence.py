from __future__ import annotations

import json
import os
from typing import Any

import asyncpg

from .base import BaseAgent
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

_PG_DSN = os.environ.get("POSTGRES_DSN", "postgresql://brain:brainsecret@postgres:5432/brain")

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

        # Load behavioral memory if consent granted
        behavioral_data = await self._load_behavioral_memory(person_id)

        user_prompt = (
            f"Person ID: {person_id}\n"
            f"Career DNA: {params.get('career_dna_summary', 'not available')}\n\n"
            f"Existing behavioral signals: {json.dumps(behavioral_data, default=str)[:500]}\n\n"
            "Analyse the career history and behavioral signals. "
            "Infer work style, risk tolerance, and motivation patterns from observable career decisions. "
            "Be conservative — only assert what the data supports."
        )

        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=1024)

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = {
                "behavioral_profile": {},
                "key_observations": [text[:300]],
                "confidence": 0.4,
                "data_basis": "parse failed",
            }

        confidence = float(parsed.get("confidence", 0.5))

        # Write back inferred attributes to behavioral memory if confidence sufficient
        if confidence >= 0.6:
            await self._write_behavioral_memory(person_id, parsed.get("behavioral_profile", {}))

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
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )

    async def _load_behavioral_memory(self, person_id: str) -> dict:
        try:
            conn = await asyncpg.connect(_PG_DSN)
            try:
                rows = await conn.fetch(
                    "SELECT attribute, value, confidence FROM behavioral_memory WHERE person_id=$1 AND consent_granted=TRUE",
                    person_id,
                )
                return {r["attribute"]: {"value": r["value"], "confidence": r["confidence"]} for r in rows}
            finally:
                await conn.close()
        except Exception:
            return {}

    async def _write_behavioral_memory(self, person_id: str, profile: dict) -> None:
        flat = {
            "risk_tolerance": profile.get("risk_tolerance"),
            "learning_agility": profile.get("learning_agility"),
            "autonomy": profile.get("work_style", {}).get("autonomy"),
            "collaboration": profile.get("work_style", {}).get("collaboration"),
        }
        try:
            conn = await asyncpg.connect(_PG_DSN)
            try:
                for attr, val in flat.items():
                    if val is not None:
                        await conn.execute(
                            """
                            INSERT INTO behavioral_memory (person_id, attribute, value, confidence, source, consent_granted)
                            VALUES ($1, $2, $3, $4, 'behavioral_agent', TRUE)
                            ON CONFLICT (person_id, attribute) DO UPDATE
                            SET value=EXCLUDED.value, confidence=GREATEST(behavioral_memory.confidence, EXCLUDED.confidence), updated_at=NOW()
                            """,
                            person_id, attr, float(val), 0.6,
                        )
            finally:
                await conn.close()
        except Exception:
            pass
