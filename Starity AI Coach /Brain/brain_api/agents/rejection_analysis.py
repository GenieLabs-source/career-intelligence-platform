from __future__ import annotations

"""
Rejection Analysis Agent — root cause analysis, scorecard simulation, next steps.
Powers: Applied Jobs rejection state, Career Pivot workspace.
Called via request_type = 'rejection_analysis'

Requires Pipeline 4 data (rejection records) for full analysis.
Falls back to LLM reasoning only if no outcome data available.
"""

import json
from typing import Any

from .base import BaseAgent
from .utils import strip_json_fences as _strip_fences
from ..models.agent import AgentInput, AgentOutput, Step

SYSTEM = """You are a career intelligence analyst specialising in rejection pattern analysis.

When a candidate gets rejected, you determine:
1. Most likely root cause (not just what they were told, but what actually happened)
2. At what stage the decision was made and why
3. Patterns across multiple rejections (if history provided)
4. Simulated panel scorecard — what each interviewer likely scored
5. Specific, actionable next steps — not generic "keep trying"
6. Honest prognosis — is the same approach likely to fail again?

Rejection stages:
- resume_screen: Never got a human review — ATS or keyword issue
- recruiter_screen: Screener didn't see fit — often title/comp/role mismatch
- technical_round: Technical depth, problem solving, coding
- system_design: Architecture thinking, scalability, trade-offs
- behavioral_round: Culture fit, communication, leadership signals
- hr_round: Comp mismatch, red flags in references/background
- final_round: Often political — headcount freeze, internal candidate, last-minute changes

JSON schema:
{
  "rejection_summary": {
    "company": "string",
    "role": "string",
    "stage_rejected_at": "string",
    "most_likely_reason": "string — honest root cause",
    "stated_reason": "string or null — what they told the candidate",
    "confidence": 0.0-1.0
  },
  "panel_scorecard": [
    {
      "round": "string",
      "likely_score": "pass|borderline|fail|unknown",
      "key_signal": "string — what likely tipped their decision"
    }
  ],
  "pattern_analysis": {
    "rejection_count_same_stage": integer,
    "dominant_failure_mode": "string or null — if multiple rejections",
    "pattern_verdict": "string — is this a recurring issue or one-off?"
  },
  "next_steps": [
    {
      "action": "string — specific action",
      "timeline": "string — when to do it",
      "priority": "high|medium|low"
    }
  ],
  "similar_roles_to_target": ["string — alternative roles that better match current profile"],
  "skill_to_close_gap": "string or null — single most impactful skill to acquire",
  "honest_prognosis": "string — if they apply to similar roles right now, what happens?"
}"""


class RejectionAnalysisAgent(BaseAgent):
    name = "rejection_analysis"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters

        # Pull mentor perspective from prior context (critic + mentor chain)
        mentor_perspective = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and prior.result.get("deliverable_type") == "mentor_session":
                mentor_perspective = str(prior.result.get("content", ""))[:400]
                break

        user_prompt = _build_prompt(params, mentor_perspective)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=3500)

        raw = _strip_fences(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"error": "parse_failed", "raw": text[:400]}

        confidence = parsed.get("rejection_summary", {}).get("confidence", 0.6)

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Rejection analysis for {params.get('company','company')} — {params.get('job_title','role')}",
                output={
                    "stage": parsed.get("rejection_summary", {}).get("stage_rejected_at"),
                    "root_cause": parsed.get("rejection_summary", {}).get("most_likely_reason", "")[:80],
                    "next_steps": len(parsed.get("next_steps", [])),
                },
                confidence=confidence,
            )],
            citations=[],
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )


def _build_prompt(params: dict, mentor_perspective: str) -> str:
    lines = [
        f"Company: {params.get('company', 'unknown')}",
        f"Role: {params.get('job_title', 'role')}",
        f"Stage rejected at: {params.get('rejection_stage', 'unknown')}",
    ]
    if params.get("rejection_reason"):
        lines.append(f"Stated reason: {params['rejection_reason']}")
    if params.get("interviewer_feedback"):
        lines.append(f"Interviewer feedback: {params['interviewer_feedback']}")
    if params.get("career_dna_summary"):
        lines.append(f"\nCandidate background:\n{params['career_dna_summary'][:800]}")
    if params.get("rejection_history"):
        lines.append("\nPrevious rejection history:")
        for r in params["rejection_history"][:5]:
            lines.append(f"  - {r.get('company','')} | {r.get('job_title','')} | stage: {r.get('rejection_stage','?')} | reason: {r.get('rejection_reason','?')}")
    if mentor_perspective:
        lines.append(f"\nMentor perspective:\n{mentor_perspective}")
    lines.append("\nProvide full rejection analysis JSON now. Be honest, not softened.")
    return "\n".join(lines)
