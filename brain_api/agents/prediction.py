from __future__ import annotations

import json
import os
from typing import Any

import httpx

from .base import BaseAgent
from .utils import parse_json_object
from ..career_dna_client import internal_headers
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

_DNA_URL = os.environ.get("CAREER_DNA_SERVICE_URL", "http://career_dna_service:8001")

SYSTEM = """You are the Prediction Agent for Job Genie's Brain.

You make calibrated probabilistic predictions about career outcomes based on Career DNA patterns.

Predictions you handle:
- Retention probability: how likely is this person to stay in this role for N years?
- Offer acceptance: what's the probability this offer gets accepted?
- Promotion timeline: how long until next promotion, given career velocity?
- Success in target role: probability this person will succeed if they make the transition?

For each prediction:
1. State the prediction clearly with a probability (0.0–1.0)
2. Name the 2-3 most important factors driving the prediction
3. State what would increase/decrease the probability
4. Give a confidence interval (e.g., "60–75% likely")
5. Acknowledge base rate: "X% of people in comparable situations did Y"

Respond with JSON:
{
  "prediction_type": "retention|offer_acceptance|promotion_timeline|transition_success",
  "prediction": {
    "probability": 0.0-1.0,
    "confidence_interval": [low, high],
    "timeline": "string or null",
    "base_rate": "comparable population stat"
  },
  "key_factors": [
    {"factor": "string", "direction": "increases|decreases", "weight": "high|medium|low"}
  ],
  "what_changes_this": ["scenario that would shift the prediction"],
  "confidence": 0.0-1.0,
  "data_quality": "high|medium|low"
}"""


class PredictionAgent(BaseAgent):
    name = "prediction"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        person_id = input.memory_handle.person_id
        params = input.parameters

        # Gather context from prior agents
        research_context = ""
        behavioral_context = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result"):
                if "findings" in prior.result:
                    research_context = prior.result.get("findings", "")
                if "behavioral_profile" in prior.result:
                    behavioral_context = json.dumps(prior.result.get("behavioral_profile", {}))

        # Fetch career DNA for trajectory analysis
        career_dna = await self._fetch_career_dna(person_id)

        user_prompt = (
            f"Goal: {input.goal}\n"
            f"Person ID: {person_id}\n\n"
            f"Career DNA: {params.get('career_dna_summary', career_dna)}\n\n"
            f"Behavioral profile: {behavioral_context or 'not available'}\n\n"
            f"Research context: {research_context[:600] or 'not available'}\n\n"
        )

        if params.get("role"):
            user_prompt += f"Role being evaluated: {params['role']}\n"
        if params.get("offer"):
            user_prompt += f"Offer details: {json.dumps(params['offer'])}\n"
        if params.get("target_role"):
            user_prompt += f"Target role: {params['target_role']}\n"

        user_prompt += "\nMake a calibrated prediction. Use base rates from the career data. Acknowledge uncertainty."

        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=1024)

        try:
            parsed = parse_json_object(text)
        except ValueError:
            parsed = {
                "prediction_type": "general",
                "prediction": {"probability": 0.5, "confidence_interval": [0.35, 0.65], "timeline": None, "base_rate": "unknown"},
                "key_factors": [],
                "what_changes_this": [],
                "confidence": 0.4,
                "data_quality": "low",
            }

        confidence = float(parsed.get("confidence", 0.5))
        citations = []
        if career_dna:
            citations.append(Citation(source="graph_node", reference="career_dna", excerpt=str(career_dna)[:200]))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Prediction: {parsed.get('prediction_type')} — probability {parsed.get('prediction', {}).get('probability', 'N/A')}",
                output=parsed.get("key_factors", []),
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )

    async def _fetch_career_dna(self, person_id: str) -> str:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(
                    f"{_DNA_URL}/career-dna/{person_id}",
                    headers=internal_headers(),
                )
                if resp.status_code == 200:
                    data = resp.json()
                    # The three most recent positions, not the first three
                    # rows: on a resume that lists PROJECTS first those were
                    # three project names and no employment at all.
                    from ..work_history import positions

                    held = positions(data)
                    roles = [r.get("title", "") for r in held[:3]]
                    skills = [s.get("skill_id", "") for s in data.get("skills", [])[:5]]
                    return f"Roles: {roles}. Top skills: {skills}"
        except Exception:
            pass
        return ""
