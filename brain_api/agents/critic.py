from __future__ import annotations

import json
from typing import Any

from .base import BaseAgent
from .utils import parse_json_object
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

SYSTEM = """You are the Critic Agent for Job Genie's Brain.

You review the outputs of other agents and assess:
1. Factual accuracy — are claims supported by the cited data?
2. Reasoning quality — does the logic hold? Are there gaps?
3. Specificity — is this specific to this person, or generic advice?
4. Confidence calibration — is the stated confidence appropriate given the evidence?
5. Actionability — can the person actually act on this?

You do NOT rewrite the output. You score it, identify flaws, and either:
- Endorse it (confidence ≥ 0.75)
- Flag issues (confidence 0.5–0.74, add annotations)
- Reject it (confidence < 0.5, provide reason)

Respond with JSON:
{
  "verdict": "endorse|flag|reject",
  "quality_score": 0.0-1.0,
  "adjusted_confidence": 0.0-1.0,
  "issues": [{"type": "factual|reasoning|generic|overconfident", "description": "..."}],
  "strengths": ["what was done well"],
  "recommendation": "endorse as-is|endorse with caveats|reject and regenerate"
}"""


class CriticAgent(BaseAgent):
    name = "critic"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        prior_outputs = context.get("prior_outputs", [])

        # Gather all prior agent outputs to review
        review_targets = []
        for prior in prior_outputs:
            if hasattr(prior, "result"):
                review_targets.append({
                    "result": prior.result,
                    "confidence": prior.confidence,
                    "citations_count": len(prior.citations),
                    "reasoning_steps": len(prior.reasoning_trace),
                })

        if not review_targets:
            return AgentOutput(
                result={"verdict": "endorse", "quality_score": 0.7, "adjusted_confidence": 0.7,
                        "issues": [], "strengths": ["No prior outputs to critique"], "recommendation": "endorse as-is"},
                confidence=0.7,
                reasoning_trace=[Step(description="No prior outputs to critique", output=None, confidence=0.7)],
                citations=[],
                cost_usd=0.0,
                tokens=TokenUsage(),
                warnings=["Critic had nothing to review"],
            )

        user_prompt = (
            f"Goal being evaluated: {input.goal}\n\n"
            f"Agent outputs to critique:\n{json.dumps(review_targets, indent=2, default=str)[:3000]}\n\n"
            f"Career DNA context: {input.parameters.get('career_dna_summary', 'not available')[:500]}\n\n"
            "Critically evaluate these outputs. Be honest about flaws. Do not be generous."
        )

        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=1024)

        try:
            parsed = parse_json_object(text)
        except ValueError:
            parsed = {
                "verdict": "flag",
                "quality_score": 0.6,
                "adjusted_confidence": 0.6,
                "issues": [{"type": "reasoning", "description": "Critic parse failed"}],
                "strengths": [],
                "recommendation": "endorse with caveats",
            }

        adjusted_conf = float(parsed.get("adjusted_confidence", 0.6))

        return AgentOutput(
            result=parsed,
            confidence=adjusted_conf,
            reasoning_trace=[Step(
                description=f"Critic verdict: {parsed.get('verdict')} — quality {parsed.get('quality_score', 0)}",
                output=parsed.get("issues", []),
                confidence=adjusted_conf,
            )],
            citations=[],
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )
