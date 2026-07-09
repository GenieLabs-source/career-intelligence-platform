from __future__ import annotations

import json
import re
from typing import Any


def correlate_cv_to_career_dna(
    resume_text: str,
    profile: dict[str, Any],
    expected_facts: dict[str, Any],
    report_text: str = "",
) -> dict[str, Any]:
    """
    Validate that a Career DNA profile/report preserves the facts expected from a CV.

    This intentionally uses deterministic checks over curated golden facts. Live AI
    tests can feed the same shape, but the default suite stays stable and local.
    """

    checks = _build_checks(expected_facts)
    matched: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    source_missing: list[dict[str, str]] = []

    profile_text = _profile_search_text(profile)
    combined_output = _normalize_text(f"{profile_text} {report_text}")
    resume_norm = _normalize_text(resume_text)

    for check in checks:
        source_ok = _contains_all(resume_norm, check["resume_terms"])
        output_ok = _contains_all(combined_output, check["output_terms"])
        item = {
            "type": check["type"],
            "label": check["label"],
            "criticality": check["criticality"],
        }
        if output_ok:
            matched.append(item)
        else:
            missing.append(item)
        if not source_ok:
            source_missing.append(item)

    unsupported_claims = _find_unsupported_claims(expected_facts, combined_output)
    metric_checks = [check for check in checks if check["type"] == "achievement_metric"]
    metric_missing = [
        item for item in missing
        if item["type"] == "achievement_metric"
    ]

    coverage = round((len(matched) / len(checks)) * 100) if checks else 100
    critical_missing = [
        item for item in missing
        if item["criticality"] == "critical"
    ]

    return {
        "coverage": coverage,
        "checks_total": len(checks),
        "matched": matched,
        "missing_critical_facts": critical_missing,
        "missing_facts": missing,
        "source_missing": source_missing,
        "unsupported_claims": unsupported_claims,
        "metric_preservation": "passed" if not metric_missing else "failed",
        "metrics_checked": len(metric_checks),
        "passed": coverage == 100 and not critical_missing and not unsupported_claims and not source_missing,
    }


def _build_checks(expected_facts: dict[str, Any]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    for role in expected_facts.get("roles", []):
        terms = [role.get("title"), role.get("company")]
        checks.append(_check("role", terms, terms, _label(terms), role.get("criticality", "critical")))

    for skill in expected_facts.get("skills", []):
        checks.append(_check("skill", [skill], [skill], str(skill), "critical"))

    for achievement in expected_facts.get("achievements", []):
        description_terms = achievement.get("description_terms") or [achievement.get("description")]
        metric = achievement.get("metric")
        if description_terms:
            checks.append(_check(
                "achievement",
                description_terms,
                description_terms,
                _label(description_terms),
                achievement.get("criticality", "critical"),
            ))
        if metric:
            checks.append(_check(
                "achievement_metric",
                [metric],
                [metric],
                str(metric),
                achievement.get("criticality", "critical"),
            ))

    for education in expected_facts.get("education", []):
        terms = [education.get("institution"), education.get("degree"), education.get("field"), education.get("year")]
        checks.append(_check("education", terms, terms, _label(terms), education.get("criticality", "supporting")))

    for certification in expected_facts.get("certifications", []):
        terms = [certification.get("name"), certification.get("issuer"), certification.get("year")]
        checks.append(_check("certification", terms, terms, _label(terms), certification.get("criticality", "supporting")))

    for additional in expected_facts.get("additional_evidence", []):
        terms = [additional.get("reason"), additional.get("text")]
        checks.append(_check("additional_evidence", terms, terms, _label(terms), additional.get("criticality", "supporting")))

    return [check for check in checks if check["resume_terms"] and check["output_terms"]]


def _check(
    fact_type: str,
    resume_terms: list[Any],
    output_terms: list[Any],
    label: str,
    criticality: str,
) -> dict[str, Any]:
    return {
        "type": fact_type,
        "resume_terms": [_normalize_term(term) for term in resume_terms if _normalize_term(term)],
        "output_terms": [_normalize_term(term) for term in output_terms if _normalize_term(term)],
        "label": label,
        "criticality": criticality,
    }


def _find_unsupported_claims(expected_facts: dict[str, Any], output_text: str) -> list[str]:
    unsupported = []
    for claim in expected_facts.get("unsupported_claims", []):
        normalized = _normalize_term(claim)
        if normalized and normalized in output_text:
            unsupported.append(str(claim))
    return unsupported


def _contains_all(haystack: str, terms: list[str]) -> bool:
    return all(term in haystack for term in terms if term)


def _profile_search_text(profile: dict[str, Any]) -> str:
    return _safe_json(profile)


def _safe_json(value: Any) -> str:
    try:
        return json.dumps(value, default=str, sort_keys=True)
    except TypeError:
        return str(value)


def _normalize_text(value: Any) -> str:
    text = str(value or "").lower()
    text = text.replace(" %", "%")
    text = re.sub(r"[^a-z0-9%+.#-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_term(value: Any) -> str:
    return _normalize_text(value)


def _label(values: list[Any]) -> str:
    return " / ".join(str(v) for v in values if v not in (None, ""))

