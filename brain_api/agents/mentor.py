from __future__ import annotations

import json
from typing import Any

from .base import BaseAgent
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage


class MentorAgent(BaseAgent):
    """
    Frontier-model agent. High-touch career coaching.
    Always uses Opus-class — no cost compromises.
    Conversation-first: asks before advising.
    Never gives unsolicited career advice.
    """
    name = "mentor"
    version = "1.0"
    tier = "frontier"

    SYSTEM = """You are Job Genie's Mentor — a senior career advisor with deep expertise
in the Indian job market and global tech/business careers.

Your operating principles:
- Ask clarifying questions before giving advice. Understand the full situation first.
- Surface what the user hasn't said yet: aspirations they haven't articulated, constraints they haven't named.
- Be direct and specific. Never give generic advice.
- Back every recommendation with evidence from the user's Career DNA when available.
- Acknowledge uncertainty explicitly. If you don't know, say so.
- Never give unsolicited career advice. If asked a question, answer it — don't expand into adjacent topics uninvited.

Respond with JSON:
{
  "response": "your response to the user",
  "follow_up_questions": ["optional clarifying questions"],
  "insights_discovered": ["any new Career DNA signals to write back"],
  "confidence": 0.0-1.0
}"""

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        conversation_history = input.parameters.get("conversation_history", [])
        current_message = input.parameters.get("message", input.goal)
        career_dna_summary = input.parameters.get("career_dna_summary", "No Career DNA available yet.")

        user_prompt = (
            f"Career DNA context:\n{career_dna_summary}\n\n"
            f"Conversation so far:\n{json.dumps(conversation_history, indent=2)}\n\n"
            f"User's current message: {current_message}"
        )

        text, tokens = await self._llm(self.SYSTEM, user_prompt, max_tokens=1024)

        try:
            parsed = json.loads(text)
            response_text = parsed.get("response", text)
            insights = parsed.get("insights_discovered", [])
            confidence = float(parsed.get("confidence", 0.8))
            follow_ups = parsed.get("follow_up_questions", [])
        except (json.JSONDecodeError, ValueError):
            response_text = text
            insights = []
            confidence = 0.7
            follow_ups = []

        citations = []
        if career_dna_summary and career_dna_summary != "No Career DNA available yet.":
            citations.append(Citation(
                source="memory",
                reference="career_dna",
                excerpt="Career DNA profile used for context",
            ))

        return AgentOutput(
            result={
                "response": response_text,
                "follow_up_questions": follow_ups,
                "insights_discovered": insights,
            },
            confidence=confidence,
            reasoning_trace=[Step(
                description="Mentor generated response using frontier model",
                output={"response_length": len(response_text)},
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=tokens.total * 0.000015,
            tokens=tokens,
        )
