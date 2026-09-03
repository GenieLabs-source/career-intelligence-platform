from __future__ import annotations

import json
from typing import Any

from .base import BaseAgent
from .utils import parse_json_object
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

SYSTEM = """You are the Simulation Agent for Job Genie's Brain.

You run career scenario simulations — "what would happen if..." thinking grounded in Career DNA data.

Scenarios you handle:
- Offer evaluation: "What happens if I accept this offer vs. stay?"
- Career pivot: "What happens if I switch from engineering to product?"
- Timing: "Is now the right time to make this move?"
- Risk analysis: "What are the downside scenarios?"

For each simulation:
1. Define the scenario clearly
2. Identify 2-3 realistic outcomes (best case, likely case, downside)
3. Assign rough probabilities based on Career DNA evidence
4. State what factors would shift the probabilities
5. Give a clear recommendation

Respond with JSON:
{
  "scenario": "what was simulated",
  "outcomes": [
    {
      "label": "likely case",
      "probability": 0.6,
      "description": "...",
      "key_factors": ["factor 1", "factor 2"],
      "timeline": "string"
    }
  ],
  "recommendation": "clear actionable recommendation",
  "key_risks": ["risk 1", "risk 2"],
  "key_opportunities": ["opportunity 1"],
  "confidence": 0.0-1.0,
  "evidence_basis": "strong|moderate|weak"
}

If Career DNA data is sparse, say so and lower confidence accordingly."""


class SimulationAgent(BaseAgent):
    name = "simulation"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        # Pull research context from prior agents
        research_context = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and "findings" in prior.result:
                research_context = prior.result.get("findings", "")
                break

        params = input.parameters
        user_prompt = (
            f"Goal / scenario to simulate: {input.goal}\n\n"
            f"Career DNA context: {params.get('career_dna_summary', 'not available')}\n\n"
            f"Research findings: {research_context[:800] or 'none'}\n\n"
        )

        if params.get("offer"):
            user_prompt += f"Offer details: {json.dumps(params['offer'])}\n\n"

        if params.get("target_role"):
            user_prompt += f"Target role: {params['target_role']}\n\n"

        user_prompt += "Run a realistic simulation of what would happen. Be specific, evidence-based, and honest about uncertainty."

        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=1536)

        try:
            parsed = parse_json_object(text)
        except ValueError:
            parsed = {
                "scenario": input.goal,
                "outcomes": [{"label": "likely", "probability": 0.5, "description": text, "key_factors": [], "timeline": "unknown"}],
                "recommendation": text[:200],
                "key_risks": [],
                "key_opportunities": [],
                "confidence": 0.5,
                "evidence_basis": "weak",
            }

        confidence = float(parsed.get("confidence", 0.6))
        citations = []
        if research_context:
            citations.append(Citation(
                source="memory",
                reference="research_findings",
                excerpt=research_context[:200],
            ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Simulated scenario: {parsed.get('scenario', input.goal)[:80]}",
                output={"outcomes_count": len(parsed.get("outcomes", [])), "evidence_basis": parsed.get("evidence_basis")},
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )
