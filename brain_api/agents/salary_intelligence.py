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

from datetime import datetime, timezone
from typing import Any

from .base import BaseAgent
from .utils import parse_json_object
from ..career_context import render_ai_context
from ..models.agent import AgentInput, AgentOutput, Step


SALARY_ESTIMATE_DISCLAIMER = (
    "AI-generated compensation estimate based on model knowledge and candidate "
    "context; no live salary source was queried. Verify against current offers "
    "and authoritative market data before making a decision."
)

SYSTEM = """You are a compensation intelligence specialist estimating tech industry salary
bands across India, US, UK, Singapore, UAE, and global remote roles.

You have no live salary feed in this request. Treat every number as an unverified model estimate,
never imply that you queried Levels.fyi, LinkedIn, AmbitionBox, Glassdoor, or another current source,
and make uncertainty visible. Still provide useful, specific ranges instead of vague language.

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
  },
  "data_quality": {
    "status": "model_estimate_unverified",
    "live_market_data_used": false,
    "verification_required": true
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

        try:
            parsed = parse_json_object(text)
            market_data = parsed.get("market_data")
            if not isinstance(market_data, dict):
                raise ValueError("Salary intelligence must include market_data")
            if not any(market_data.get(key) for key in ("p25", "p50_median", "p75", "p90_top")):
                raise ValueError("Salary intelligence must include at least one market band")
        except ValueError as exc:
            parsed = {
                "error": "invalid_ai_response",
                "message": "The AI salary response did not match the required contract.",
                "raw": text[:300],
                "parse_error": str(exc),
            }

        _attach_data_quality(parsed)

        try:
            confidence = (
                0.0
                if parsed.get("error")
                else min(max(float(parsed.get("market_data", {}).get("confidence", 0.65)), 0.0), 1.0)
            )
        except (TypeError, ValueError):
            confidence = 0.0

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
            cost_usd=self._cost(tokens),
            tokens=tokens,
            warnings=[] if parsed.get("error") else [SALARY_ESTIMATE_DISCLAIMER],
        )


def _attach_data_quality(result: dict[str, Any]) -> None:
    market_data = result.get("market_data")
    reported_basis = None
    if isinstance(market_data, dict):
        reported_basis = market_data.get("data_source")
        market_data["data_source"] = (
            "AI model estimate; no live compensation source queried"
        )
        market_data["verification_status"] = "unverified_model_estimate"
    quality = {
        "status": "model_estimate_unverified",
        "live_market_data_used": False,
        "verification_required": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "disclaimer": SALARY_ESTIMATE_DISCLAIMER,
    }
    if reported_basis:
        quality["model_reported_reference_basis"] = reported_basis
    result["data_quality"] = quality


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
        lines.append(
            f"\nCareer DNA context:\n{render_ai_context(career_dna)}"
        )
    if params.get("career_dna_profile"):
        lines.append(
            "\nStructured Career DNA profile:\n"
            + render_ai_context(params["career_dna_profile"])
        )
    lines.append(
        "\nCareer preferences and constraints:\n"
        + render_ai_context({
            "goals": params.get("goals", []),
            "motivators": params.get("motivators", []),
            "work_style": params.get("work_style", []),
            "constraints": params.get("constraints", []),
        })
    )
    rendered_fields = {
        "target_role",
        "job_title",
        "location",
        "seniority",
        "years_of_experience",
        "current_ctc",
        "ctc_inr",
        "offer_ctc",
        "company",
        "career_dna_summary",
        "career_dna_profile",
        "goals",
        "motivators",
        "work_style",
        "constraints",
    }
    additional_context = {
        key: value for key, value in params.items() if key not in rendered_fields
    }
    if additional_context:
        lines.append(
            "\nAdditional or miscellaneous caller context:\n"
            + render_ai_context(additional_context)
        )

    lines.append(
        "\nProvide full salary intelligence JSON now. Every salary value is an "
        "unverified model estimate and must be presented with that limitation."
    )
    return "\n".join(lines)
