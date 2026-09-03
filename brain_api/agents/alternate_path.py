from __future__ import annotations

"""
Alternate Path Agent — non-linear career pivots the candidate may not have considered.
Powers: Career Intelligence 'Alternate career paths', Career Pivot workspace.
Called via request_type = 'alternate_path'

Surfaces paths that:
- Use their existing skills in unexpected ways
- Avoid their stated constraints (location, comp floor, industry exclusions)
- Have shorter time-to-value than the linear path
- Are trending in demand (not declining sectors)
"""

from typing import Any

from .base import BaseAgent
from .utils import parse_json_object
from ..career_context import render_ai_context
from ..models.agent import AgentInput, AgentOutput, Step

SYSTEM = """You are a non-linear career strategist. You identify career paths that most people
in a given role never consider — paths that leverage existing skills in unexpected directions,
bypass crowded markets, or take advantage of emerging demand.

You are NOT a cheerleader. You give honest assessments including:
- How long each path realistically takes
- The skill delta to get there
- Salary comparison vs linear path
- How competitive the path is

Categories of alternate paths to consider:
1. Diagonal — move function AND seniority simultaneously (e.g. SWE → PM at the same company)
2. Cross-industry — same function, different vertical (e.g. fintech SWE → climate tech SWE)
3. Founder-adjacent — use domain expertise in startups, VC, or as an advisor
4. Independent — consulting, fractional CTO, teaching, content
5. Geographic arbitrage — same role, different market with better comp/opportunity
6. Skill-led pivot — double down on an emerging skill that opens a new career category

JSON schema:
{
  "current_role": "string",
  "linear_path": {
    "next_step": "string",
    "timeline": "string",
    "competition_level": "high|medium|low",
    "why_consider_alternatives": "string"
  },
  "alternate_paths": [
    {
      "path_name": "string",
      "category": "diagonal|cross_industry|founder_adjacent|independent|geographic|skill_led",
      "description": "string — what this path looks like concretely",
      "why_this_candidate": "string — what in their Career DNA makes them suited",
      "skill_delta": ["string — what they need to acquire"],
      "timeline_to_viable": "string",
      "salary_comparison": "string — vs linear path",
      "competition_level": "high|medium|low",
      "first_move": "string — single most important first step to take",
      "confidence": 0.0-1.0
    }
  ],
  "recommended_path": "string — name of the path you'd recommend and why",
  "warning": "string or null — any honest caution about the candidate's situation"
}"""


class AlternatePathAgent(BaseAgent):
    name = "alternate_path"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters

        # Pull simulation output if simulation agent ran first
        sim_output = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and prior.result.get("scenarios"):
                sim_output = render_ai_context(prior.result.get("scenarios", []))
                break

        user_prompt = _build_prompt(params, sim_output)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=4096)

        try:
            parsed = parse_json_object(text)
            paths = parsed.get("alternate_paths")
            if not isinstance(paths, list) or not paths:
                raise ValueError("Alternate-path response must include at least one path")
        except ValueError as exc:
            parsed = {
                "error": "invalid_ai_response",
                "message": "The AI alternate-path response did not match the required contract.",
                "raw": text[:400],
                "parse_error": str(exc),
            }

        paths = parsed.get("alternate_paths", [])
        confidences = []
        for path in paths:
            if not isinstance(path, dict):
                continue
            try:
                confidences.append(min(max(float(path.get("confidence", 0.6)), 0.0), 1.0))
            except (TypeError, ValueError):
                continue
        confidence = sum(confidences) / len(confidences) if confidences else 0.0

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Alternate path analysis from {params.get('current_role', 'current role')}",
                output={
                    "paths_identified": len(paths),
                    "recommended": parsed.get("recommended_path", "")[:60],
                },
                confidence=confidence,
            )],
            citations=[],
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )


def _build_prompt(params: dict, sim_output: str) -> str:
    lines = [
        f"Current role: {params.get('current_role', 'unknown')}",
        f"Years of experience: {params.get('years_of_experience', 'unknown')}",
        f"Location: {params.get('location', 'unknown')}",
    ]
    if params.get("career_dna_summary"):
        lines.append(
            "\nCareer DNA summary:\n"
            + render_ai_context(params["career_dna_summary"])
        )
    if params.get("career_dna_profile"):
        lines.append(
            "\nFull structured Career DNA:\n"
            + render_ai_context(params["career_dna_profile"])
        )
    if params.get("goals"):
        lines.append(f"\nStated goals: {params['goals']}")
    if params.get("constraints"):
        lines.append(f"\nConstraints: {params['constraints']}")
    if params.get("motivators"):
        lines.append(f"\nMotivators: {params['motivators']}")
    if sim_output:
        lines.append(f"\nSimulation scenarios already explored:\n{sim_output}")
    rendered_fields = {
        "current_role",
        "years_of_experience",
        "location",
        "career_dna_summary",
        "career_dna_profile",
        "goals",
        "constraints",
        "motivators",
    }
    additional_context = {
        key: value for key, value in params.items() if key not in rendered_fields
    }
    if additional_context:
        lines.append(
            "\nAdditional or miscellaneous caller context:\n"
            + render_ai_context(additional_context)
        )
    lines.append("\nIdentify 3-5 non-obvious alternate career paths. Be specific and honest.")
    return "\n".join(lines)
