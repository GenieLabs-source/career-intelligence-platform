from __future__ import annotations

"""
Salary Intelligence Agent — market benchmarks, peer comparison, negotiation floor.

Produces:
  - Salary range for target role/location/seniority
  - Candidate's current CTC vs market percentile
  - Peer company comparison (what competitors pay)
  - Negotiation floor and stretch targets
  - Red flags in offers (below-market, low equity, etc.)

Called via request_type = 'salary_intelligence'
Note: No live market API today — uses LLM knowledge + Career DNA salary records.
      When a salary data API is connected (Levels.fyi, Glassdoor), plug in here.
"""

import json
from typing import Any

from .base import BaseAgent
from .utils import strip_json_fences as _strip_fences
from ..models.agent import AgentInput, AgentOutput, Step

SYSTEM = """You are a compensation intelligence specialist with deep knowledge of tech industry
salary bands across India, US, UK, Singapore, UAE, and global remote roles.

You provide honest, specific, data-grounded salary intelligence — not vague ranges.

Sources you draw from (in your training data):
- Levels.fyi compensation data
- LinkedIn salary insights
- AmbitionBox (India-specific)
- Glassdoor industry reports
- Offer letter patterns from comparable roles

Principles:
- Be specific. Give actual numbers, not "competitive salary".
- State the year your data is from and caveat if it may be outdated.
- Factor in: role level, years of experience, company stage (startup vs FAANG), location, equity.
- For India: separate base + bonus + ESOP/RSU + joining bonus
- For US: base + bonus + RSU (4-year vest) + signing
- Flag offers that are below market without being alarmist.

Always respond with JSON:
{
  "target_role": "string",
  "location": "string",
  "seniority": "string",
  "market_data": {
    "p25": "string — e.g. ₹28L / $120K",
    "p50_median": "string",
    "p75": "string",
    "p90_top": "string",
    "data_source": "string — what sources you drew from",
    "data_year": "string",
    "confidence": 0.0-1.0
  },
  "candidate_position": {
    "current_ctc": "string or null",
    "estimated_percentile": "string — e.g. 58th percentile",
    "vs_market": "above_market|at_market|below_market|significantly_below",
    "gap_to_median": "string or null — e.g. +₹8L to reach market median"
  },
  "peer_company_bands": [
    {
      "company": "string",
      "role": "string",
      "band": "string — salary range",
      "notes": "string — equity, stage, perks"
    }
  ],
  "negotiation_strategy": {
    "floor": "string — minimum to accept",
    "target": "string — what to ask for",
    "stretch": "string — what to ask if they push back",
    "levers": ["string — non-salary levers: equity, joining bonus, title, remote, etc."],
    "red_flags": ["string — things in the offer to watch out for"],
    "script": "string — 2-3 sentence negotiation opener"
  },
  "equity_analysis": {
    "summary": "string — how to think about the equity component",
    "vesting_watch": "string or null — any cliff/acceleration clauses to ask about"
  }
}"""


class SalaryIntelligenceAgent(BaseAgent):
    name = "salary_intelligence"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters
        user_prompt = _build_prompt(params)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=3500)

        raw = _strip_fences(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"error": "parse_failed", "raw": text[:300]}

        confidence = parsed.get("market_data", {}).get("confidence", 0.65)

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Salary intelligence for {params.get('target_role','role')} in {params.get('location','market')}",
                output={
                    "median": parsed.get("market_data", {}).get("p50_median"),
                    "percentile": parsed.get("candidate_position", {}).get("estimated_percentile"),
                    "vs_market": parsed.get("candidate_position", {}).get("vs_market"),
                },
                confidence=confidence,
            )],
            citations=[],
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )


def _build_prompt(params: dict) -> str:
    lines = []

    role = params.get("target_role") or params.get("job_title", "")
    location = params.get("location", "Bangalore, India")
    seniority = params.get("seniority", "senior")
    yoe = params.get("years_of_experience")
    current_ctc = params.get("current_ctc") or params.get("ctc_inr")
    offer_ctc = params.get("offer_ctc")
    company = params.get("company", "")
    career_dna = params.get("career_dna_summary", "")

    lines.append(f"Target role: {role}")
    lines.append(f"Location: {location}")
    lines.append(f"Seniority: {seniority}")
    if yoe:
        lines.append(f"Years of experience: {yoe}")
    if current_ctc:
        lines.append(f"Current CTC: {current_ctc}")
    if offer_ctc:
        lines.append(f"Offer received: {offer_ctc} — evaluate this against market")
    if company:
        lines.append(f"Target company: {company}")
    if career_dna:
        lines.append(f"\nCareer DNA context:\n{career_dna[:800]}")

    lines.append("\nProvide full salary intelligence JSON now.")
    return "\n".join(lines)
