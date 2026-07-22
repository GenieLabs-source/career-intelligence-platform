from __future__ import annotations


REQUIRED_JOB_MATCH_DIMENSIONS = {
    "skill_alignment",
    "experience_relevance",
    "behavioral_fit",
    "motivational_alignment",
    "career_narrative_fit",
    "cultural_fit",
    "financial_alignment",
    "growth_trajectory",
    "hidden_strengths",
    "job_readiness",
    "retention_probability",
}


def job_match_error(job: dict, message: str, trace_id: str | None = None) -> dict:
    return {
        "match_key": job.get("match_key", ""),
        "url": job.get("url", ""),
        "job_title": job.get("job_title", ""),
        "company": job.get("company", ""),
        "location": job.get("location", ""),
        "source": job.get("source", ""),
        "overall_score": None,
        "tier": "Unavailable",
        "top_3_reasons": [],
        "top_3_risks": [],
        "dimensions": {},
        "evidence_coverage": {},
        "error": message,
        "match_source": "brain_unavailable",
        "analysis_mode": "fallback_required",
        "ai_semantic_used": False,
        "fallback_used": True,
        "grounding_verified": False,
        "trace_id": trace_id,
    }


def job_match_response(job: dict, agent_output: dict, trace_id: str | None = None) -> dict:
    result = agent_output.get("result", {}) or {}
    warnings = agent_output.get("warnings", []) or []
    dimensions = result.get("dimensions", {})
    if result.get("error"):
        return job_match_error(job, result.get("message") or result.get("error"), trace_id=trace_id)
    if warnings and not dimensions:
        return job_match_error(job, "; ".join(str(w) for w in warnings[:2]), trace_id=trace_id)
    if not dimensions:
        return job_match_error(job, "Brain did not return 11-dimension match data.", trace_id=trace_id)
    invalid_reason = _dimension_validation_error(dimensions)
    if invalid_reason:
        return job_match_error(job, invalid_reason, trace_id=trace_id)

    career_dna_grounding = result.get("career_dna_grounding")
    grounding_declared = isinstance(career_dna_grounding, dict)
    grounding_verified = bool(
        grounding_declared
        and career_dna_grounding.get("grounding_eligible") is True
        and career_dna_grounding.get("authoritative") is True
    )
    unverified_fallback = grounding_declared and not grounding_verified

    return {
        "match_key": job.get("match_key", ""),
        "url": job.get("url", ""),
        "job_title": job.get("job_title", ""),
        "company": job.get("company", ""),
        "location": job.get("location", ""),
        "source": job.get("source", ""),
        "overall_score": result.get("overall_score", 0),
        "tier": result.get("tier", "Weak"),
        "top_3_reasons": result.get("top_3_reasons_to_apply", []),
        "top_3_risks": result.get("top_3_risks", []),
        "dimensions": dimensions,
        "evidence_coverage": result.get("evidence_coverage", {}),
        "match_source": "brain_unverified" if unverified_fallback else "brain",
        "analysis_mode": (
            "ai_semantic_unverified" if unverified_fallback else "ai_semantic"
        ),
        "ai_semantic_used": True,
        "fallback_used": unverified_fallback,
        "grounding_verified": grounding_verified if grounding_declared else None,
        "trace_id": trace_id,
    }


def _dimension_validation_error(dimensions: dict) -> str | None:
    if not isinstance(dimensions, dict):
        return "Brain returned malformed match dimensions."

    missing = sorted(REQUIRED_JOB_MATCH_DIMENSIONS - set(dimensions))
    if missing:
        return f"Brain returned incomplete 11-dimension match data: missing {', '.join(missing[:4])}."

    for name in REQUIRED_JOB_MATCH_DIMENSIONS:
        dimension = dimensions.get(name)
        if not isinstance(dimension, dict):
            return f"Brain returned malformed dimension '{name}'."
        score = dimension.get("score")
        if not isinstance(score, (int, float)) or score < 0 or score > 100:
            return f"Brain returned invalid score for dimension '{name}'."
        if not str(dimension.get("rationale") or "").strip():
            return f"Brain returned missing rationale for dimension '{name}'."
        if dimension.get("signal") not in {"strong", "moderate", "weak", "unknown"}:
            return f"Brain returned invalid signal for dimension '{name}'."
    return None
