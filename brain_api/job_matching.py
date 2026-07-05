from __future__ import annotations


def job_match_error(job: dict, message: str) -> dict:
    return {
        "url": job.get("url", ""),
        "job_title": job.get("job_title", ""),
        "company": job.get("company", ""),
        "overall_score": None,
        "tier": "Unavailable",
        "top_3_reasons": [],
        "top_3_risks": [],
        "dimensions": {},
        "error": message,
    }


def job_match_response(job: dict, agent_output: dict) -> dict:
    result = agent_output.get("result", {}) or {}
    warnings = agent_output.get("warnings", []) or []
    if result.get("error"):
        return job_match_error(job, result.get("message") or result.get("error"))
    if warnings and not result.get("dimensions"):
        return job_match_error(job, "; ".join(str(w) for w in warnings[:2]))
    if not result.get("dimensions"):
        return job_match_error(job, "Brain did not return 11-dimension match data.")

    return {
        "url": job.get("url", ""),
        "job_title": job.get("job_title", ""),
        "company": job.get("company", ""),
        "overall_score": result.get("overall_score", 0),
        "tier": result.get("tier", "Weak"),
        "top_3_reasons": result.get("top_3_reasons_to_apply", []),
        "top_3_risks": result.get("top_3_risks", []),
        "dimensions": result.get("dimensions", {}),
    }
