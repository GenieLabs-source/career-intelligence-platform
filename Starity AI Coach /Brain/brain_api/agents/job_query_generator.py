from __future__ import annotations

"""
Job Query Generator Agent — Brain intelligence that generates optimised Google Jobs
search queries from a candidate's career DNA.

Called BEFORE the scraper runs. The scraper executes whatever queries this agent produces.
No hardcoded queries anywhere in the pipeline.
"""

import json
from typing import Any

from .base import BaseAgent
from .utils import strip_json_fences as _strip
from ..models.agent import AgentInput, AgentOutput, Step

SYSTEM = """You are the Job Search Intelligence Engine for Job Genie.

Your job: given a candidate's career DNA, generate highly targeted Google Jobs search queries
that will surface real, relevant job postings for them.

Rules:
- Generate exactly 6-8 queries. Quality over quantity.
- Each query must be a clean, natural-language Google Jobs search string (no boolean operators like site: or OR)
- Vary the queries: some use current title, some use target title, some use skill combinations
- Include location in queries where specified
- Target seniority level accurately — do not generate junior queries for senior candidates or vice versa
- Prioritise recent postings by keeping queries specific (specific titles surface less noise)
- Think like a recruiter writing a job title, not a candidate writing a resume

Return JSON:
{
  "queries": [
    {
      "query": "Senior Product Manager fintech remote India",
      "intent": "direct title match",
      "expected_results": "senior PM roles in fintech, remote"
    },
    ...
  ],
  "inferred_title": "Senior Product Manager",
  "inferred_seniority": "Senior (6-10 years)",
  "reasoning": "1-2 sentences on how you read the candidate's DNA"
}"""


class JobQueryGeneratorAgent(BaseAgent):
    name = "job_query_generator"
    version = "1.0"
    tier = "triage"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters
        user_prompt = _build_prompt(params)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=1500)
        raw = _strip(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            # Fallback: extract any JSON object
            import re
            m = re.search(r'\{.*\}', raw, re.DOTALL)
            parsed = json.loads(m.group(0)) if m else {"queries": [], "inferred_title": "Professional"}

        queries = parsed.get("queries", [])
        # Ensure we always have at least something
        if not queries:
            title = params.get("current_title") or params.get("target_title") or "professional"
            loc = (params.get("locations") or ["India"])[0]
            queries = [{"query": f"{title} jobs {loc}", "intent": "fallback"}]

        return AgentOutput(
            result=parsed,
            confidence=0.9,
            reasoning_trace=[Step(
                description=f"Generated {len(queries)} job search queries",
                output={
                    "inferred_title": parsed.get("inferred_title"),
                    "inferred_seniority": parsed.get("inferred_seniority"),
                    "query_count": len(queries),
                },
                confidence=0.9,
            )],
            citations=[],
            cost_usd=tokens.total * 0.0000008,
            tokens=tokens,
        )


def _build_prompt(params: dict) -> str:
    lines = ["Candidate career DNA:"]

    if params.get("current_title"):
        lines.append(f"Current title: {params['current_title']}")
    if params.get("target_title"):
        lines.append(f"Target title: {params['target_title']}")
    if params.get("experience_years"):
        lines.append(f"Experience: {params['experience_years']} years")
    if params.get("skills"):
        skills = params["skills"]
        if isinstance(skills, list):
            skills = ", ".join(skills[:15])
        lines.append(f"Key skills: {skills}")
    if params.get("industries"):
        lines.append(f"Industries: {', '.join(params['industries'][:4])}")
    if params.get("locations"):
        lines.append(f"Preferred locations: {', '.join(params['locations'][:3])}")
    if params.get("job_functions"):
        lines.append(f"Job functions of interest: {', '.join(params['job_functions'][:5])}")
    if params.get("resume_summary"):
        lines.append(f"\nResume summary:\n{params['resume_summary'][:600]}")

    lines.append("\nGenerate the search queries now.")
    return "\n".join(lines)
