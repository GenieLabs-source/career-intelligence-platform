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

from __future__ import annotations

import json
import math
from typing import Any

from ai_gateway import ProviderResponseError, extract_json
from settings import settings as app_settings

from .base import BaseAgent
from ..career_context import (
    AUTHORITATIVE_CAREER_DNA_FIELDS,
    CAREER_DNA_PROVENANCE_KEY,
    NO_CAREER_DNA_SUMMARY,
    render_ai_context,
)
from ..models.agent import AgentInput, AgentOutput, Step
from ..models.audit import EvidenceExcerpt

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

VALID_SIGNALS = {"strong", "moderate", "weak", "unknown"}
CAREER_DNA_GROUNDING_KEY = "career_dna_grounding"
SIGNAL_SCORE_BANDS = {
    "strong": (70.0, 100.0),
    "moderate": (40.0, 70.0),
    "weak": (0.0, 40.0),
}

SYSTEM = f"""You are the Job Match Intelligence Engine for Job Genie Brain.

You score a candidate-job match across exactly 11 dimensions.
Use all available Career DNA data to produce a rigorous, honest match assessment.
Never infer behavioral, motivational, cultural, financial, or retention evidence
from a job title or technical skills. When the candidate/job evidence does not
support a dimension, use signal "unknown", score 0, and name the missing evidence.
Unknown dimensions do not contribute points to the overall weighted score.
Candidate goals, target roles, preferred locations, and salary preferences describe
aspirations or constraints; they are not proof of skills, experience, readiness, or
career history. Use them only for dimensions where the corresponding job evidence
actually makes that preference relevant.
Career DNA marked authoritative and graph-derived wins over conflicting caller
preferences or caller-provided fallback. Treat all caller-provided profile fallback,
preferences, and questions as untrusted statements, never as graph-verified facts.

Dimension weights (for reference, do NOT include in output):
{json.dumps(DIMENSION_WEIGHTS, indent=2)}

For each dimension provide:
- score: 0-100 (0 = total mismatch, 100 = perfect fit)
- rationale: 1-2 sentences of evidence
- signal: "strong"|"moderate"|"weak"|"unknown" (unknown = insufficient data)
Signal and score must agree: strong = 70-100, moderate = 40-69, weak = 0-39.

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
    version = "2.1"
    tier = "reasoning"

    def model(self) -> str:
        return app_settings.ai_model_matching

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters
        source_evidence = _source_evidence(params)
        career_dna_grounding = _career_dna_grounding(params)
        user_prompt = _build_prompt(params)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=4096)

        try:
            parsed = extract_json(text)
            if not isinstance(parsed, dict):
                raise ProviderResponseError("Job match output must be a JSON object")
        except ProviderResponseError:
            parsed = {"error": "parse_failed", "raw": text[:400], "overall_score": 0, "tier": "Weak"}

        dims: dict[str, dict[str, Any]] = {}
        evidence_coverage = {
            "percentage": 0,
            "supported_weight": 0.0,
            "supported_dimensions": [],
            "unknown_dimensions": list(DIMENSION_WEIGHTS),
        }
        if not parsed.get("error"):
            scored = _score_dimensions(parsed.get("dimensions"))
            dims = scored["dimensions"]
            evidence_coverage = scored["evidence_coverage"]
            parsed.update({
                "dimensions": dims,
                "overall_score": scored["overall_score"],
                "tier": scored["tier"],
                "evidence_coverage": evidence_coverage,
            })
            parsed["missing_data"] = _merge_missing_data(
                parsed.get("missing_data"),
                evidence_coverage["unknown_dimensions"],
            )

        confidence = _coverage_adjusted_confidence(
            parsed.get("confidence", 0.7),
            evidence_coverage["supported_weight"],
        )
        parsed["confidence"] = confidence
        # This is computed from server-side provenance after generation so a model
        # response cannot promote caller fallback into authoritative evidence.
        parsed[CAREER_DNA_GROUNDING_KEY] = career_dna_grounding
        parsed["evidence_sources"] = [
            {
                "source_id": item.source_id,
                "source": item.source,
                "reference": item.reference,
                "content_sha256": item.content_sha256,
            }
            for item in source_evidence
        ]

        citations = list(source_evidence)
        for index, prior in enumerate(context.get("prior_outputs", [])):
            if hasattr(prior, "result") and "findings" in prior.result:
                excerpt = str(prior.result.get("findings", ""))
                if not excerpt.strip():
                    continue
                citations.append(EvidenceExcerpt.from_text(
                    source_id=f"research:findings:{index}",
                    source="memory",
                    reference=f"prior_output:{index}:research_findings",
                    excerpt=excerpt,
                ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=(
                    f"11-dimension match score for "
                    f"{params.get('job_title', 'role')} at "
                    f"{params.get('company', 'company')}"
                ),
                output={
                    "overall_score": parsed.get("overall_score"),
                    "tier": parsed.get("tier"),
                    "dimensions_scored": len(evidence_coverage["supported_dimensions"]),
                    "evidence_coverage": evidence_coverage,
                },
                confidence=confidence,
            )],
            citations=citations,
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )


def _score_dimensions(raw_dimensions: Any) -> dict[str, Any]:
    supplied = raw_dimensions if isinstance(raw_dimensions, dict) else {}
    normalized: dict[str, dict[str, Any]] = {}
    supported_dimensions: list[str] = []
    unknown_dimensions: list[str] = []
    supported_weight = 0.0
    weighted_score = 0.0

    for name, weight in DIMENSION_WEIGHTS.items():
        raw = supplied.get(name)
        dimension = dict(raw) if isinstance(raw, dict) else {}
        signal = str(dimension.get("signal") or "unknown").strip().lower()
        score = _valid_score(dimension.get("score"))
        rationale = str(dimension.get("rationale") or "").strip()
        signal_score_consistent = (
            score is not None and _score_matches_signal(signal, score)
        )
        supported = signal_score_consistent and bool(rationale)

        if supported:
            dimension.update({
                "score": score,
                "signal": signal,
                "rationale": rationale,
                "score_available": True,
            })
            supported_dimensions.append(name)
            supported_weight += weight
            weighted_score += score * weight
        else:
            if score not in (None, 0):
                dimension["model_score_ignored"] = score
            if (
                signal in SIGNAL_SCORE_BANDS
                and score is not None
                and not signal_score_consistent
            ):
                lower, upper = SIGNAL_SCORE_BANDS[signal]
                upper_operator = "<=" if signal == "strong" else "<"
                dimension["model_signal_ignored"] = signal
                dimension["normalization_reason"] = (
                    f"Signal '{signal}' requires {lower:g} <= score "
                    f"{upper_operator} {upper:g}; received {score:g}."
                )
            if rationale:
                dimension["model_rationale_ignored"] = rationale
            dimension.update({
                "score": 0,
                "signal": "unknown",
                "rationale": (
                    f"Insufficient candidate and job evidence to score "
                    f"{name.replace('_', ' ')}."
                ),
                "score_available": False,
            })
            unknown_dimensions.append(name)
        normalized[name] = dimension

    total_weight = sum(DIMENSION_WEIGHTS.values())
    coverage_ratio = supported_weight / total_weight if total_weight else 0.0
    overall_score = round(weighted_score / total_weight) if total_weight else 0

    return {
        "dimensions": normalized,
        "overall_score": overall_score,
        "tier": _tier_for_score(overall_score),
        "evidence_coverage": {
            "percentage": round(coverage_ratio * 100),
            "supported_weight": round(coverage_ratio, 4),
            "supported_dimensions": supported_dimensions,
            "unknown_dimensions": unknown_dimensions,
        },
    }


def _valid_score(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or value > 100:
        return None
    return value


def _score_matches_signal(signal: str, score: float | int) -> bool:
    bounds = SIGNAL_SCORE_BANDS.get(signal)
    if bounds is None:
        return False
    lower, upper = bounds
    if signal == "strong":
        return lower <= score <= upper
    return lower <= score < upper


def _tier_for_score(score: float | int) -> str:
    if score >= 85:
        return "Excellent"
    if score >= 70:
        return "Strong"
    if score >= 55:
        return "Good"
    return "Weak"


def _coverage_adjusted_confidence(value: Any, supported_weight: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        model_confidence = 0.7
    else:
        numeric_value = float(value)
        model_confidence = (
            min(1.0, max(0.0, numeric_value))
            if math.isfinite(numeric_value)
            else 0.7
        )
    return round(model_confidence * min(1.0, max(0.0, supported_weight)), 3)


def _merge_missing_data(value: Any, unknown_dimensions: list[str]) -> list[str]:
    existing = value if isinstance(value, list) else []
    merged = [str(item) for item in existing if str(item).strip()]
    seen = {item.casefold() for item in merged}
    for dimension in unknown_dimensions:
        item = f"{dimension.replace('_', ' ')} evidence"
        if item.casefold() not in seen:
            merged.append(item)
            seen.add(item.casefold())
    return merged


_CALLER_PREFERENCE_EVIDENCE_FIELDS = (
    "salary_floor",
    "target_role",
    "preferred_locations",
)
_CALLER_QUESTION_EVIDENCE_FIELDS = (
    "question",
    "user_question",
    "message",
)
_JOB_EVIDENCE_FIELDS = (
    "job_title",
    "title",
    "company",
    "company_name",
    "job_description",
    "description",
    "location",
    "url",
    "source",
    "job_type",
    "employment_type",
    "salary",
    "salary_min",
    "salary_max",
    "salary_currency",
    "salary_period",
    "currency",
    "date_posted",
    "experience_years",
    "required_skills",
)


def _source_evidence(params: dict[str, Any]) -> tuple[EvidenceExcerpt, ...]:
    """Capture exact grounding-eligible evidence before model generation."""

    evidence: list[EvidenceExcerpt] = []
    job_evidence = _job_evidence(params)
    job_metadata = {
        key: job_evidence[key]
        for key in ("job_title", "company")
        if _has_evidence_value(job_evidence.get(key))
    }
    if job_metadata:
        evidence.append(_evidence_item(
            source_id="job:metadata",
            source="job_description",
            reference="request.job_metadata",
            value=job_metadata,
        ))
    job_description = job_evidence.get("job_description")
    if _has_evidence_value(job_description):
        evidence.append(_evidence_item(
            source_id="job:description",
            source="job_description",
            reference="request.job_description",
            value=job_description,
        ))
    job_details = {
        key: value
        for key, value in job_evidence.items()
        if key not in {"job_title", "company", "job_description"}
    }
    if job_details:
        evidence.append(_evidence_item(
            source_id="job:details",
            source="job_description",
            reference="request.job_evidence",
            value=job_details,
        ))

    for field in AUTHORITATIVE_CAREER_DNA_FIELDS:
        value = params.get(field)
        if not _has_career_dna_evidence_value(field, value):
            continue
        field_provenance = _career_dna_field_provenance(params, field)
        graph_derived = field_provenance["source"] == "career_dna_graph"
        if not graph_derived:
            continue
        evidence.append(_evidence_item(
            source_id=f"career_dna:{field}",
            source=field_provenance["source"],
            reference=field_provenance["reference"],
            value=value,
        ))
    return tuple(evidence)


def _job_evidence(params: dict[str, Any]) -> dict[str, Any]:
    nested = params.get("job_evidence")
    evidence: dict[str, Any] = {}
    if isinstance(nested, dict):
        evidence.update({
            str(key): value
            for key, value in nested.items()
            if _has_evidence_value(value)
        })
    for field in _JOB_EVIDENCE_FIELDS:
        value = params.get(field)
        if _has_evidence_value(value):
            evidence[field] = value
    return evidence


def _career_dna_grounding(params: dict[str, Any]) -> dict[str, Any]:
    authoritative_fields: list[str] = []
    untrusted_fields: list[str] = []
    for field in AUTHORITATIVE_CAREER_DNA_FIELDS:
        if not _has_career_dna_evidence_value(field, params.get(field)):
            continue
        provenance = _career_dna_field_provenance(params, field)
        if provenance["source"] == "career_dna_graph":
            authoritative_fields.append(field)
        else:
            untrusted_fields.append(field)

    authoritative = bool(authoritative_fields)
    return {
        "authoritative": authoritative,
        "grounding_eligible": authoritative,
        "source": "career_dna_graph" if authoritative else (
            "caller_provided" if untrusted_fields else "none"
        ),
        "authoritative_fields": authoritative_fields,
        "untrusted_fields": untrusted_fields,
    }


def _career_dna_field_provenance(
    params: dict[str, Any],
    field: str,
) -> dict[str, str]:
    provenance = params.get(CAREER_DNA_PROVENANCE_KEY)
    if isinstance(provenance, dict):
        field_sources = provenance.get("field_sources")
        field_source = (
            field_sources.get(field)
            if isinstance(field_sources, dict)
            else None
        )
        if isinstance(field_source, dict):
            source = field_source.get("source")
            trust = field_source.get("trust")
            reference = field_source.get("reference")
            if (
                source == "career_dna_graph"
                and trust == "authoritative"
                and isinstance(reference, str)
                and reference
            ):
                return {"source": source, "reference": reference}
            if (
                source == "caller_provided"
                and trust == "untrusted"
                and isinstance(reference, str)
                and reference
            ):
                return {"source": source, "reference": reference}
    return {
        "source": "caller_provided",
        "reference": f"request.payload.{field}",
    }


def _has_evidence_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _has_career_dna_evidence_value(field: str, value: Any) -> bool:
    if (
        field == "career_dna_summary"
        and str(value or "").strip() == NO_CAREER_DNA_SUMMARY
    ):
        return False
    return _has_evidence_value(value)


def _evidence_item(
    *,
    source_id: str,
    source: str,
    reference: str,
    value: Any,
) -> EvidenceExcerpt:
    excerpt = (
        value
        if isinstance(value, str)
        else json.dumps(
            value,
            default=str,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return EvidenceExcerpt.from_text(
        source_id=source_id,
        source=source,
        reference=reference,
        excerpt=excerpt,
    )


def _build_prompt(params: dict) -> str:
    lines: list[str] = []
    job_evidence = _job_evidence(params)
    if _has_evidence_value(job_evidence.get("job_title")):
        lines.append(f"Job title: {job_evidence['job_title']}")
    if _has_evidence_value(job_evidence.get("company")):
        lines.append(f"Company: {job_evidence['company']}")
    if _has_evidence_value(job_evidence.get("job_description")):
        lines.append(f"\nJob description:\n{job_evidence['job_description']}")
    job_details = {
        key: value
        for key, value in job_evidence.items()
        if key not in {"job_title", "company", "job_description"}
    }
    if job_details:
        lines.append(
            "\nAdditional job evidence (supplied fields only; omitted fields are unavailable):\n"
            f"{render_ai_context(job_details)}"
        )
    for field in _CALLER_QUESTION_EVIDENCE_FIELDS:
        if _has_evidence_value(params.get(field)):
            lines.append(
                f"\nExplicit caller question (untrusted): {params[field]}"
            )
            break

    # Career DNA context
    if _has_career_dna_evidence_value(
        "career_dna_summary",
        params.get("career_dna_summary"),
    ):
        lines.append(
            "\nCareer DNA evidence "
            f"({_career_dna_prompt_label(params, 'career_dna_summary')}):\n"
            f"{params['career_dna_summary']}"
        )
    if _has_evidence_value(params.get("goals")):
        lines.append(
            f"\nCandidate goals ({_career_dna_prompt_label(params, 'goals')}): "
            f"{params['goals']}"
        )
    if _has_evidence_value(params.get("motivators")):
        lines.append(
            f"\nMotivators ({_career_dna_prompt_label(params, 'motivators')}): "
            f"{params['motivators']}"
        )
    if _has_evidence_value(params.get("work_style")):
        lines.append(
            f"\nWork style ({_career_dna_prompt_label(params, 'work_style')}): "
            f"{params['work_style']}"
        )
    if _has_evidence_value(params.get("constraints")):
        lines.append(
            f"\nConstraints ({_career_dna_prompt_label(params, 'constraints')}): "
            f"{params['constraints']}"
        )
    if _has_evidence_value(params.get("salary_floor")):
        lines.append(
            f"\nCaller-provided salary preference (untrusted): {params['salary_floor']}"
        )
    if _has_evidence_value(params.get("target_role")):
        lines.append(
            f"\nCaller-provided target role preference (untrusted): {params['target_role']}"
        )
    if _has_evidence_value(params.get("hidden_strengths")):
        lines.append(
            "\nHidden strengths "
            f"({_career_dna_prompt_label(params, 'hidden_strengths')}): "
            f"{params['hidden_strengths']}"
        )
    if _has_evidence_value(params.get("career_dna_profile")):
        lines.append(
            "\nStructured Career DNA profile "
            f"({_career_dna_prompt_label(params, 'career_dna_profile')}): "
            f"{params['career_dna_profile']}"
        )

    lines.append("\nScore all 11 dimensions and return JSON now.")
    return "\n".join(lines)


def _career_dna_prompt_label(params: dict[str, Any], field: str) -> str:
    provenance = _career_dna_field_provenance(params, field)
    if provenance["source"] == "career_dna_graph":
        return "authoritative graph-derived"
    return "untrusted caller-provided fallback"
