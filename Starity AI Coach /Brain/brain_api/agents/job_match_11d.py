from __future__ import annotations

"""
11-Dimension Job Match Agent — replaces basic job_match with full Career DNA × Job DNA scoring.

The 11 dimensions (from Product Vision):
  1.  Skill Alignment        — technical + functional skill coverage
  2.  Experience Relevance   — role history depth for this specific function
  3.  Behavioral Fit         — work style vs company culture
  4.  Motivational Alignment — what energises candidate vs what the role offers
  5.  Career Narrative Fit   — does this role make sense in their trajectory?
  6.  Cultural Fit           — values, pace, structure preference alignment
  7.  Financial Alignment    — candidate salary floor vs role band
  8.  Growth Trajectory      — does this role accelerate or plateau their path?
  9.  Hidden Strengths       — unobvious skills that give them an edge for this role
  10. Job Readiness          — can they start and succeed now, or do they need 3-6 months prep?
  11. Retention Probability  — candidate-side: will they stay 12-24 months? (also used recruiter-side)

Each dimension scores 0-100. Overall match = weighted average.
Tier: Excellent ≥85, Strong ≥70, Good ≥55, Weak <55.

Called via request_type = 'job_match' (replaces the basic version)
"""

import json
from typing import Any

from .base import BaseAgent
from .utils import strip_json_fences as _strip_fences
from ..models.agent import AgentInput, AgentOutput, Step, Citation

DIMENSION_WEIGHTS = {
    "skill_alignment":       0.20,
    "experience_relevance":  0.15,
    "behavioral_fit":        0.10,
    "motivational_alignment":0.10,
    "career_narrative_fit":  0.10,
    "cultural_fit":          0.08,
    "financial_alignment":   0.08,
    "growth_trajectory":     0.08,
    "hidden_strengths":      0.05,
    "job_readiness":         0.04,
    "retention_probability": 0.02,
}

SYSTEM = f"""You are the Job Match Intelligence Engine for Job Genie Brain.

You score a candidate-job match across exactly 11 dimensions.
Use all available Career DNA data to produce a rigorous, honest match assessment.

Dimension weights (for reference, do NOT include in output):
{json.dumps(DIMENSION_WEIGHTS, indent=2)}

For each dimension provide:
- score: 0-100 (0 = total mismatch, 100 = perfect fit)
- rationale: 1-2 sentences of evidence
- signal: "strong"|"moderate"|"weak"|"unknown" (unknown = insufficient data)

Overall match tier:
- Excellent: ≥85 weighted score
- Strong: ≥70
- Good: ≥55
- Weak: <55

JSON schema:
{{
  "job_title": "string",
  "company": "string",
  "overall_score": integer 0-100,
  "tier": "Excellent|Strong|Good|Weak",
  "dimensions": {{
    "skill_alignment":        {{"score": integer, "rationale": "string", "signal": "string"}},
    "experience_relevance":   {{"score": integer, "rationale": "string", "signal": "string"}},
    "behavioral_fit":         {{"score": integer, "rationale": "string", "signal": "string"}},
    "motivational_alignment": {{"score": integer, "rationale": "string", "signal": "string"}},
    "career_narrative_fit":   {{"score": integer, "rationale": "string", "signal": "string"}},
    "cultural_fit":           {{"score": integer, "rationale": "string", "signal": "string"}},
    "financial_alignment":    {{"score": integer, "rationale": "string", "signal": "string"}},
    "growth_trajectory":      {{"score": integer, "rationale": "string", "signal": "string"}},
    "hidden_strengths":       {{"score": integer, "rationale": "string", "signal": "string"}},
    "job_readiness":          {{"score": integer, "rationale": "string", "signal": "string"}},
    "retention_probability":  {{"score": integer, "rationale": "string", "signal": "string"}}
  }},
  "top_3_reasons_to_apply": ["string"],
  "top_3_risks": ["string"],
  "missing_data": ["string — Career DNA fields that would improve this score"],
  "confidence": 0.0-1.0
}}"""


class JobMatch11DAgent(BaseAgent):
    name = "job_match_11d"
    version = "2.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters
        user_prompt = _build_prompt(params)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=4096)

        raw = _strip_fences(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"error": "parse_failed", "raw": text[:400], "overall_score": 0, "tier": "Weak"}

        # Recalculate weighted score to ensure consistency
        dims = parsed.get("dimensions", {})
        if dims:
            weighted = sum(
                dims.get(d, {}).get("score", 0) * w
                for d, w in DIMENSION_WEIGHTS.items()
            )
            parsed["overall_score"] = round(weighted)
            if weighted >= 85:
                parsed["tier"] = "Excellent"
            elif weighted >= 70:
                parsed["tier"] = "Strong"
            elif weighted >= 55:
                parsed["tier"] = "Good"
            else:
                parsed["tier"] = "Weak"

        confidence = parsed.get("confidence", 0.7)

        citations = []
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and "findings" in prior.result:
                citations.append(Citation(
                    source="memory",
                    reference="research_findings",
                    excerpt=str(prior.result.get("findings", ""))[:150],
                ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"11-dimension match score for {params.get('job_title','role')} at {params.get('company','company')}",
                output={
                    "overall_score": parsed.get("overall_score"),
                    "tier": parsed.get("tier"),
                    "dimensions_scored": len(dims),
                },
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )


def _build_prompt(params: dict) -> str:
    lines = [
        f"Job title: {params.get('job_title', 'unknown')}",
        f"Company: {params.get('company', 'unknown')}",
    ]
    if params.get("job_description"):
        lines.append(f"\nJob description:\n{params['job_description'][:1000]}")

    # Career DNA context
    if params.get("career_dna_summary"):
        lines.append(f"\nCareer DNA (roles + skills):\n{params['career_dna_summary'][:800]}")
    if params.get("goals"):
        lines.append(f"\nCandidate goals: {params['goals']}")
    if params.get("motivators"):
        lines.append(f"\nMotivators: {params['motivators']}")
    if params.get("work_style"):
        lines.append(f"\nWork style: {params['work_style']}")
    if params.get("constraints"):
        lines.append(f"\nConstraints: {params['constraints']}")
    if params.get("salary_floor"):
        lines.append(f"\nSalary floor: {params['salary_floor']}")
    if params.get("hidden_strengths"):
        lines.append(f"\nHidden strengths: {params['hidden_strengths']}")

    lines.append("\nScore all 11 dimensions and return JSON now.")
    return "\n".join(lines)
