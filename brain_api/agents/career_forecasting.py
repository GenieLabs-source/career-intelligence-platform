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

SYSTEM = """You are the Career Forecasting Agent for Job Genie's Brain — candidate-facing only.

You build 3–5 year career forecasts grounded in Career DNA trajectory data.
You do NOT give generic advice. Every forecast is specific to this person's actual career history.

A good forecast:
1. States where the person is NOW (role, seniority, trajectory velocity)
2. Projects 2–3 realistic paths forward over the next 3–5 years
3. For each path: milestone roles, required skill investments, timing, probability
4. Identifies the ONE highest-leverage move in the next 12 months
5. Names the biggest risk to each path

Respond with JSON:
{
  "current_state": {
    "role": "string",
    "seniority": "string",
    "trajectory_velocity": "fast|normal|slow",
    "career_stage": "early|growth|peak|transition"
  },
  "forecast_paths": [
    {
      "path_name": "string",
      "probability": 0.0-1.0,
      "milestones": [
        {"year": 1, "role": "string", "key_investment": "string"}
      ],
      "required_skills": ["skill 1", "skill 2"],
      "biggest_risk": "string"
    }
  ],
  "highest_leverage_move": "the single most impactful action in next 12 months",
  "data_confidence": 0.0-1.0,
  "comparable_trajectories": "how many similar Career DNA paths found"
}"""


class CareerForecastingAgent(BaseAgent):
    name = "career_forecasting"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        person_id = input.memory_handle.person_id
        params = input.parameters

        # Fetch trajectory data for target role if specified
        trajectory_data = {}
        if params.get("target_role"):
            trajectory_data = await self._fetch_trajectory(
                current_role=params.get("current_role", ""),
                target_role=params["target_role"],
            )

        # Pull prior research
        research_context = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and "findings" in prior.result:
                research_context = prior.result.get("findings", "")
                break

        user_prompt = (
            f"Goal: {input.goal}\n"
            f"Person ID: {person_id}\n\n"
            f"Career DNA:\n{params.get('career_dna_summary', 'not available')}\n\n"
            f"Structured Career DNA:\n{str(params.get('career_dna_profile') or '')[:3500]}\n\n"
            f"Goals and constraints:\n{json.dumps({'goals': params.get('goals', []), 'motivators': params.get('motivators', []), 'work_style': params.get('work_style', []), 'constraints': params.get('constraints', []), 'hidden_strengths': params.get('hidden_strengths', [])}, default=str)[:2000]}\n\n"
            f"Target role: {params.get('target_role', 'not specified')}\n\n"
            f"Career trajectory data from Career DNA graph:\n{json.dumps(trajectory_data, default=str)[:1200]}\n\n"
            f"Research context: {research_context[:600] or 'none'}\n\n"
            "Build a realistic 3–5 year career forecast. Use the trajectory data to ground probabilities. "
            "Be honest about what the data shows. If Career DNA is sparse, say so and lower confidence."
        )

        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=2048)

        try:
            parsed = parse_json_object(text)
            paths = parsed.get("forecast_paths")
            leverage = parsed.get("highest_leverage_move")
            if not isinstance(paths, list) or not paths:
                raise ValueError("Career forecast must include at least one path")
            if not isinstance(leverage, str) or not leverage.strip():
                raise ValueError("Career forecast must include a highest-leverage move")
        except ValueError as exc:
            parsed = {
                "error": "invalid_ai_response",
                "message": "The AI career forecast did not match the required contract.",
                "current_state": {},
                "forecast_paths": [],
                "highest_leverage_move": "",
                "data_confidence": 0.0,
                "comparable_trajectories": "unknown",
                "parse_error": str(exc),
            }

        try:
            confidence = min(max(float(parsed.get("data_confidence", 0.5)), 0.0), 1.0)
        except (TypeError, ValueError):
            confidence = 0.0
        citations = []
        if trajectory_data.get("total_cases", 0) > 0:
            citations.append(Citation(
                source="graph_node",
                reference="trajectory_query",
                excerpt=f"{trajectory_data.get('total_cases')} comparable cases, basis: {trajectory_data.get('basis')}",
            ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Career forecast — {len(parsed.get('forecast_paths', []))} paths, {trajectory_data.get('total_cases', 0)} comparable cases",
                output={"paths": [p.get("path_name") for p in parsed.get("forecast_paths", [])]},
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )

    async def _fetch_trajectory(self, current_role: str, target_role: str) -> dict:
        if not current_role or not target_role:
            return {}
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.post(
                    f"{_DNA_URL}/career-dna/trajectory",
                    headers=internal_headers(),
                    json={
                        "current_role": current_role,
                        "target_role": target_role,
                        "max_years": 7,
                        "limit": 25,
                    },
                )
                return resp.json() if resp.status_code == 200 else {}
        except Exception:
            return {}
