from __future__ import annotations

import os
import time
from typing import Any

from anthropic import AsyncAnthropic

from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

MODEL_BY_TIER = {
    "triage":    "claude-haiku-4-5-20251001",
    "reasoning": "claude-sonnet-4-6",
    "frontier":  "claude-opus-4-8",
}


class BaseAgent:
    """
    All agents inherit from this. Provides:
    - LLM call helpers (correct model for tier)
    - Structured output with mandatory reasoning_trace + citations
    """
    name: str = "base"
    version: str = "1.0"
    tier: str = "reasoning"

    def model(self) -> str:
        return MODEL_BY_TIER[self.tier]

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        raise NotImplementedError

    def eval_suite(self) -> dict[str, Any]:
        return {"canonical": [], "adversarial": [], "bias": []}

    async def _llm(self, system: str, user: str, max_tokens: int = 1024) -> tuple[str, TokenUsage]:
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key or api_key.startswith(("placeholder", "sk-ant-...")):
            raise RuntimeError("LLM provider is not configured. Set ANTHROPIC_API_KEY to enable this Brain agent.")

        start = time.monotonic()
        response = await _client.messages.create(
            model=self.model(),
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        text = response.content[0].text
        usage = TokenUsage(
            input=response.usage.input_tokens,
            output=response.usage.output_tokens,
        )
        return text, usage


class StubAgent(BaseAgent):
    """
    Placeholder for agents not yet implemented.
    Returns a pass-through result so the pipeline works end-to-end.
    """

    def __init__(self, name: str = "stub"):
        self.name = name
        self.version = "0.0-stub"
        self.tier = "triage"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        return AgentOutput(
            result={"status": "stub", "agent": self.name, "goal": input.goal},
            confidence=0.5,
            reasoning_trace=[Step(
                description=f"Stub agent {self.name} executed — not yet implemented",
                output=None,
                confidence=0.5,
            )],
            citations=[],
            cost_usd=0.0,
            tokens=TokenUsage(),
            warnings=[f"Agent '{self.name}' is a stub — replace with real implementation"],
        )
