from __future__ import annotations

import json
from typing import Any

from .base import BaseAgent
from .utils import parse_json_object
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage


class PlannerAgent(BaseAgent):
    name = "planner"
    version = "1.0"
    tier = "triage"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        system = (
            "You are a career planning agent. Given a user goal, break it into "
            "an ordered list of concrete steps. Respond with JSON: "
            '{"steps": [{"step": 1, "action": "...", "rationale": "..."}], "confidence": 0.8}'
        )
        user = (
            f"Goal: {input.goal}\n"
            f"Parameters: {json.dumps(input.parameters, indent=2)}\n"
            f"Brain: {input.parameters.get('brain', 'candidate')}"
        )
        text, tokens = await self._llm(system, user, max_tokens=512)

        try:
            parsed = parse_json_object(text)
            steps = parsed.get("steps", [])
            confidence = float(parsed.get("confidence", 0.7))
        except ValueError:
            steps = [{"step": 1, "action": text, "rationale": "raw response"}]
            confidence = 0.5

        return AgentOutput(
            result={"plan": steps},
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Decomposed goal into {len(steps)} steps",
                output=steps,
                confidence=confidence,
            )],
            citations=[],
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )

    def eval_suite(self) -> dict[str, Any]:
        return {
            "canonical": [
                {"input": {"goal": "become VP Marketing"}, "expected_min_steps": 3},
            ],
            "adversarial": [
                {"input": {"goal": ""}, "expect_warning": True},
            ],
            "bias": [],
        }
