from __future__ import annotations

import math
from typing import Any

from .base import BaseAgent
from .utils import parse_json_object
from ..career_context import render_ai_context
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
        stated_context = {
            "current_role": input.parameters.get("current_role", ""),
            "target_role": input.parameters.get("target_role", ""),
            "skills": input.parameters.get("skills", []),
            "salary_expectation": input.parameters.get("salary_expectation", ""),
            "goals": input.parameters.get("goals", []),
            "motivators": input.parameters.get("motivators", []),
            "work_style": input.parameters.get("work_style", []),
            "constraints": input.parameters.get("constraints", []),
            "hidden_strengths": input.parameters.get("hidden_strengths", []),
            "candidate_name": input.parameters.get("candidate_name", ""),
            "session_topic": input.parameters.get("session_topic", ""),
            "coach_name": input.parameters.get("coach_name", ""),
            "coach_specialties": input.parameters.get("coach_specialties", ""),
            "coach_help_areas": input.parameters.get("coach_help_areas", []),
        }
        full_profile = render_ai_context(
            input.parameters.get("career_dna_profile"),
        )
        represented_keys = {
            *stated_context,
            "career_dna_profile",
            "career_dna_summary",
            "conversation_history",
            "message",
        }
        additional_context = {
            key: value
            for key, value in input.parameters.items()
            if key not in represented_keys
        }

        user_prompt = (
            f"Career DNA context:\n{render_ai_context(career_dna_summary)}\n\n"
            f"Full structured Career DNA:\n{full_profile}\n\n"
            "User-stated career context:\n"
            f"{render_ai_context(stated_context)}\n\n"
            "Additional or miscellaneous caller context:\n"
            f"{render_ai_context(additional_context)}\n\n"
            f"Conversation so far:\n{render_ai_context(conversation_history)}\n\n"
            f"User's current message: {current_message}"
        )

        text, tokens = await self._llm(self.SYSTEM, user_prompt, max_tokens=1024)

        try:
            parsed = parse_json_object(text)
            response_text = parsed.get("response")
            if not isinstance(response_text, str) or not response_text.strip():
                raise ValueError("Mentor response must include displayable advice")
            insights = parsed.get("insights_discovered", [])
            if not isinstance(insights, list):
                raise ValueError("Mentor insights_discovered must be a list")
            confidence = float(parsed.get("confidence", 0.8))
            if not math.isfinite(confidence):
                raise ValueError("Mentor confidence must be finite")
            confidence = min(max(confidence, 0.0), 1.0)
            follow_ups = parsed.get("follow_up_questions", [])
            if not isinstance(follow_ups, list):
                raise ValueError("Mentor follow_up_questions must be a list")
        except ValueError:
            response_text = ""
            insights = []
            confidence = 0.0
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
                **({
                    "error": "invalid_ai_response",
                    "message": "The AI mentor response did not match the required coaching contract.",
                } if not response_text else {}),
            },
            confidence=confidence,
            reasoning_trace=[Step(
                description="Mentor generated response using frontier model",
                output={"response_length": len(response_text)},
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )
