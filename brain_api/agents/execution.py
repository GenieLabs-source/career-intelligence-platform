from __future__ import annotations

import json
from typing import Any

from .base import BaseAgent
from .utils import strip_json_fences as _strip_fences
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

# ── System prompts per deliverable type ──────────────────────────────────────

SYSTEM_BASE = """You are the Execution Agent for Job Genie's Brain.
You receive a goal, Career DNA context, and research findings — then produce the specific deliverable.

Principles:
- Specific over generic. Use the person's actual experience and skills.
- Evidence-based: reference data from career DNA and research when available.
- Honest: if the person has a significant gap, name it clearly with path to close it.
- Concise: no filler sentences.

Always respond with valid JSON matching the schema for the deliverable type."""

SYSTEM_COVER_LETTER = SYSTEM_BASE + """

DELIVERABLE: Cover Letter

Produce a compelling, specific cover letter. Structure:
1. Opening hook — why THIS company + role matters to the candidate personally
2. Proof paragraph — 2-3 specific achievements from their career that directly map to the role
3. Why-us paragraph — what excites them about the company's mission/product (not generic praise)
4. Closing — confident, no clichés

Rules:
- Max 4 paragraphs, ~250-350 words total
- Never use: "I am writing to apply", "I am a passionate", "I would be a great fit"
- Every claim must reference something real from their career
- Write in first-person, confident but not arrogant

JSON schema:
{
  "deliverable_type": "cover_letter",
  "subject_line": "string — email subject if sending cold",
  "body": "string — full cover letter text",
  "word_count": integer,
  "key_hooks": ["string — top 3 reasons why this letter will stand out"],
  "gaps_disclosed": ["string — any gaps the candidate should address in the interview"],
  "confidence": 0.0-1.0
}"""

SYSTEM_ATS_SCORE = SYSTEM_BASE + """

DELIVERABLE: ATS Score Analysis

Analyse the resume text against the job description using ATS (Applicant Tracking System) logic.

ATS systems look for:
1. Keyword match — exact and semantic matches between JD and resume
2. Title match — how well the person's title history maps to the target role title
3. Section completeness — all required sections present (experience, skills, education)
4. Quantification — percentage of bullet points with numbers/metrics
5. Skill coverage — JD required skills present vs missing in resume

JSON schema:
{
  "deliverable_type": "ats_score",
  "score": integer 0-100,
  "grade": "A|B|C|D|F",
  "percentile": "string — e.g. top 20% for this role",
  "keyword_matches": ["string — keywords found in both JD and resume"],
  "missing_keywords": ["string — keywords in JD but absent from resume"],
  "section_scores": {
    "experience_match": 0-100,
    "skills_match": 0-100,
    "title_match": 0-100,
    "quantification_rate": 0-100,
    "section_completeness": 0-100
  },
  "critical_fixes": [
    {
      "issue": "string",
      "fix": "string — concrete action",
      "impact": "high|medium|low"
    }
  ],
  "resume_bullets_to_improve": [
    {
      "original": "string",
      "improved": "string",
      "reason": "string"
    }
  ],
  "confidence": 0.0-1.0
}"""

SYSTEM_RESUME_TAILOR = SYSTEM_BASE + """

DELIVERABLE: Tailored Resume

Rewrite the resume to maximise match for the target role. Focus on:
1. Summary — rewrite to mirror the language and priorities of the JD
2. Key bullet points — improve top 5 bullet points to be more quantified and relevant
3. Skills section — reorder to put most relevant skills first
4. Title alignment — suggest if candidate should adjust their title framing

JSON schema:
{
  "deliverable_type": "resume_tailor",
  "tailored_summary": "string — rewritten professional summary",
  "improved_bullets": [
    {"original": "string", "improved": "string", "reason": "string"}
  ],
  "skills_reordered": ["string — top 8 skills in order of JD relevance"],
  "title_suggestion": "string or null",
  "match_boost_estimate": "string — e.g. from 58% to 79% match",
  "confidence": 0.0-1.0
}"""

SYSTEM_GENERAL = SYSTEM_BASE + """

JSON schema:
{
  "deliverable_type": "string",
  "content": "string — main deliverable text",
  "structured_output": {},
  "rationale": "string",
  "confidence": 0.0-1.0
}"""

_SYSTEM_BY_TYPE = {
    "cover_letter": SYSTEM_COVER_LETTER,
    "ats_score": SYSTEM_ATS_SCORE,
    "resume_tailor": SYSTEM_RESUME_TAILOR,
}


class ExecutionAgent(BaseAgent):
    name = "execution"
    version = "2.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        # Pull research findings from prior context
        research_findings = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and "findings" in prior.result:
                research_findings = prior.result.get("findings", "")
                break

        # Determine deliverable type from goal
        deliverable_type = _infer_deliverable_type(input.goal)
        system = _SYSTEM_BY_TYPE.get(deliverable_type, SYSTEM_GENERAL)

        user_prompt = self._build_prompt(input, research_findings, deliverable_type)
        text, tokens = await self._llm(system, user_prompt, max_tokens=3000)

        # Strip markdown fences if present
        raw = text.strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.rsplit("```", 1)[0].strip()

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {
                "deliverable_type": deliverable_type,
                "content": text,
                "structured_output": {},
                "rationale": "direct response",
                "confidence": 0.6,
            }

        confidence = float(parsed.get("confidence", 0.7))
        citations = []
        if research_findings:
            citations.append(Citation(
                source="memory",
                reference="research_agent_findings",
                excerpt=research_findings[:200],
            ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Produced {parsed.get('deliverable_type', deliverable_type)} based on goal and Career DNA",
                output={"deliverable_type": parsed.get("deliverable_type"), "confidence": confidence},
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=tokens.total * 0.000003,
            tokens=tokens,
        )

    def _build_prompt(self, input: AgentInput, research_findings: str, deliverable_type: str) -> str:
        params = input.parameters
        lines = [f"Goal: {input.goal}"]

        if params.get("career_dna_summary"):
            lines.append(f"\nCandidate Career DNA:\n{params['career_dna_summary']}")

        if research_findings:
            lines.append(f"\nResearch findings:\n{research_findings[:1000]}")

        if params.get("target_role"):
            lines.append(f"\nTarget role: {params['target_role']}")

        if params.get("company"):
            lines.append(f"\nCompany: {params['company']}")

        if params.get("job_description"):
            lines.append(f"\nJob description:\n{params['job_description'][:1500]}")

        if params.get("resume_text"):
            lines.append(f"\nResume text:\n{params['resume_text'][:2000]}")

        if params.get("message"):
            lines.append(f"\nSpecific request: {params['message']}")

        lines.append(f"\nProduce the {deliverable_type} now. Use the person's actual experience — no generic content.")
        return "\n".join(lines)


def _infer_deliverable_type(goal: str) -> str:
    goal_lower = goal.lower()
    if "cover letter" in goal_lower:
        return "cover_letter"
    if "ats" in goal_lower or "ats score" in goal_lower:
        return "ats_score"
    if "tailor" in goal_lower or "resume" in goal_lower:
        return "resume_tailor"
    if "interview" in goal_lower:
        return "interview_prep"
    if "action plan" in goal_lower:
        return "action_plan"
    return "general"
