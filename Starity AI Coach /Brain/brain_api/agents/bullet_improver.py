from __future__ import annotations

"""
Bullet Improver Agent — inline resume bullet point improvement.
Identified gap: not in PRD, surfaced from screen analysis.

Takes a single resume bullet (or a list) and rewrites each one to:
- Start with a strong action verb
- Include a metric or quantified outcome
- Surface the business impact, not just the task
- Match the seniority level of the target role

This is called by the Brain when request_type = 'bullet_improve'.
"""

import json
from typing import Any

from .base import BaseAgent
from .utils import strip_json_fences as _strip_fences
from ..models.agent import AgentInput, AgentOutput, Step, Citation

SYSTEM = """You are an expert resume coach specialising in bullet point rewriting.

Rules for every bullet:
1. Start with a strong, specific action verb (not "Responsible for", "Helped", "Worked on")
2. Quantify the outcome — numbers, percentages, scale, time saved, revenue impact
3. Show business impact, not just the activity
4. Keep it to one line (max 2 lines for very complex achievements)
5. Match seniority — IC bullets emphasise technical depth; manager bullets emphasise team/org impact

Verb bank (use these, or stronger alternatives):
Architected, Designed, Led, Built, Reduced, Increased, Shipped, Delivered, Automated,
Optimised, Migrated, Launched, Grew, Improved, Negotiated, Mentored, Scaled, Refactored

Anti-patterns to remove:
- "Responsible for..." → what did you actually do?
- "Worked with team to..." → you or the team? Be specific
- "Helped improve..." → by how much?
- "Various tasks including..." → name them

JSON schema (always return this):
{
  "bullets": [
    {
      "original": "string",
      "improved": "string",
      "changes_made": ["string — list of specific changes: added metric, stronger verb, etc."],
      "confidence": 0.0-1.0,
      "missing_info": "string or null — what the candidate should fill in (e.g. 'add the % improvement metric')"
    }
  ],
  "overall_score_before": integer 0-100,
  "overall_score_after": integer 0-100,
  "seniority_match": "strong|moderate|weak",
  "top_tip": "string — single most important improvement pattern for this person"
}"""


class BulletImproverAgent(BaseAgent):
    name = "bullet_improver"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters
        bullets = params.get("bullets", [])
        target_role = params.get("target_role", "")
        seniority = params.get("seniority", "mid")

        if not bullets:
            # If single bullet passed as string
            single = params.get("bullet") or params.get("message", "")
            if single:
                bullets = [single]

        if not bullets:
            return AgentOutput(
                result={"error": "No bullets provided. Pass 'bullets': ['...'] in payload."},
                confidence=0.0,
                reasoning_trace=[],
                citations=[],
                cost_usd=0,
                tokens=None,
            )

        user_prompt = _build_prompt(bullets, target_role, seniority)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=2000)

        raw = _strip_fences(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"bullets": [], "raw": text, "confidence": 0.5}

        avg_confidence = (
            sum(b.get("confidence", 0.7) for b in parsed.get("bullets", []))
            / max(len(parsed.get("bullets", [])), 1)
        )

        return AgentOutput(
            result=parsed,
            confidence=avg_confidence,
            reasoning_trace=[Step(
                description=f"Improved {len(bullets)} bullet(s) for {target_role or 'target role'} at {seniority} level",
                output={
                    "bullets_improved": len(parsed.get("bullets", [])),
                    "score_before": parsed.get("overall_score_before"),
                    "score_after": parsed.get("overall_score_after"),
                },
                confidence=avg_confidence,
            )],
            citations=[],
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )


def _build_prompt(bullets: list[str], target_role: str, seniority: str) -> str:
    lines = []
    if target_role:
        lines.append(f"Target role: {target_role} ({seniority} level)")
    lines.append(f"\nImprove these {len(bullets)} resume bullet(s):")
    for i, b in enumerate(bullets, 1):
        lines.append(f"{i}. {b}")
    lines.append("\nReturn JSON with improved versions. If a bullet is already excellent, keep it and note why.")
    return "\n".join(lines)
