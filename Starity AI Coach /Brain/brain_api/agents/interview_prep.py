from __future__ import annotations

"""
Interview Prep Agent — predictive question set, company intel, strategy, mock session.
Powers: Applied Jobs 'Prepare Interview' action, Interview War Room workspace.
Called via request_type = 'interview_prep'
"""

import json
from typing import Any

from .base import BaseAgent
from ..models.agent import AgentInput, AgentOutput, Step
from .utils import strip_json_fences as _strip_fences

SYSTEM = """You are a senior interview coach. Produce a concise but precise interview prep package.

STRICT LIMITS — stay within these or the response will be truncated:
- technical: exactly 3 questions
- system_design: exactly 2 questions
- behavioral: exactly 3 questions
- role_specific: exactly 2 questions
- candidate_hot_spots: exactly 2 entries
- questions_to_ask: exactly 3 items
- prep_plan: 2 items per day max, 1 sentence each
- Keep all string values under 150 chars. Be specific, not exhaustive.

JSON schema (return this exactly):
{
  "company": "string",
  "role": "string",
  "interview_style": {
    "format": "string",
    "culture_emphasis": "string",
    "known_for": ["string", "string"],
    "red_flags_they_look_for": ["string", "string"]
  },
  "predicted_questions": {
    "technical": [{"question": "string", "why_asked": "string", "strong_answer_hints": "string"}],
    "system_design": [{"question": "string", "scope": "string", "key_components": ["string"]}],
    "behavioral": [{"question": "string", "competency": "string", "star_framework": "string"}],
    "role_specific": [{"question": "string", "context": "string"}]
  },
  "candidate_hot_spots": [
    {"area": "string", "likely_probe": "string", "prep_move": "string"}
  ],
  "questions_to_ask": ["string"],
  "prep_plan": {
    "day_minus_2": ["string", "string"],
    "day_minus_1": ["string", "string"],
    "day_of": ["string", "string"]
  },
  "confidence": 0.0
}"""


class InterviewPrepAgent(BaseAgent):
    name = "interview_prep"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters

        # Pull research findings if research agent ran first
        research = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and "findings" in prior.result:
                research = prior.result.get("findings", "")
                break

        user_prompt = _build_prompt(params, research)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=4096)

        raw = _strip_fences(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            # Store the stripped raw (not original text) so we can see what failed
            parsed = {"error": "parse_failed", "raw": raw[:500], "parse_error": str(exc), "confidence": 0.5}

        confidence = float(parsed.get("confidence", 0.72))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Interview prep for {params.get('company','company')} — {params.get('job_title','role')}",
                output={
                    "questions_generated": sum(
                        len(parsed.get("predicted_questions", {}).get(k, []))
                        for k in ["technical", "system_design", "behavioral", "role_specific"]
                    ),
                    "hot_spots": len(parsed.get("candidate_hot_spots", [])),
                },
                confidence=confidence,
            )],
            citations=[],
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )


def _build_prompt(params: dict, research: str) -> str:
    lines = [
        f"Company: {params.get('company', 'target company')}",
        f"Role: {params.get('job_title', 'role')}",
        f"Seniority: {params.get('seniority', 'senior')}",
    ]
    if params.get("interview_date"):
        lines.append(f"Interview date: {params['interview_date']}")
    if params.get("career_dna_summary"):
        lines.append(f"\nCandidate background:\n{params['career_dna_summary'][:800]}")
    if params.get("job_description"):
        lines.append(f"\nJob description:\n{params['job_description'][:800]}")
    if research:
        lines.append(f"\nResearch findings:\n{research[:600]}")
    lines.append("\nProduce the full interview prep package JSON now.")
    return "\n".join(lines)
