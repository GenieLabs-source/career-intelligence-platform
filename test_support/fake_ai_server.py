from __future__ import annotations

import argparse
import hmac
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


MATCH_DIMENSION_WEIGHTS = {
    "skill_alignment": 0.20,
    "experience_relevance": 0.15,
    "behavioral_fit": 0.10,
    "motivational_alignment": 0.10,
    "career_narrative_fit": 0.10,
    "cultural_fit": 0.08,
    "financial_alignment": 0.08,
    "growth_trajectory": 0.08,
    "hidden_strengths": 0.05,
    "job_readiness": 0.04,
    "retention_probability": 0.02,
}
MATCH_DIMENSIONS = list(MATCH_DIMENSION_WEIGHTS)


def _messages_text(payload: dict[str, Any]) -> str:
    parts = []
    system = payload.get("system")
    if isinstance(system, str):
        parts.append(system)
    for message in payload.get("messages", []):
        if not isinstance(message, dict):
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    parts.append(str(block.get("text") or block.get("content") or ""))
    return "\n".join(parts)


def _resume_source(prompt: str) -> str:
    marker = "Résumé text:"
    marker_index = prompt.rfind(marker)
    if marker_index < 0:
        return prompt
    return prompt[marker_index + len(marker):].lstrip()


def _source_excerpt(source: str, *candidates: str) -> str | None:
    for candidate in candidates:
        match = re.search(re.escape(candidate), source, flags=re.IGNORECASE)
        if match is not None:
            return source[match.start():match.end()]
    return None


def _source_line(source: str, *required_terms: str) -> str | None:
    for line in source.splitlines():
        stripped = line.strip().lstrip("- ").strip()
        lowered = stripped.casefold()
        if stripped and all(term.casefold() in lowered for term in required_terms):
            return stripped
    return None


def _resume_extraction(prompt: str = "") -> dict[str, Any]:
    source = _resume_source(prompt)
    lowered = source.casefold()
    is_product_manager = "principal product manager" in lowered
    is_product_marketing = "product marketing manager" in lowered

    if is_product_manager:
        title = "Principal Product Manager"
        employer = "HealthLoop" if "healthloop" in lowered else None
    elif is_product_marketing:
        title = "Product Marketing Manager"
        employer = None
    else:
        title = "Senior Backend Engineer"
        employer = "FinGrid" if "fingrid" in lowered else None

    role_evidence = _source_line(
        source,
        title,
        *(tuple([employer]) if employer else ()),
    ) or _source_excerpt(source, title)
    role: dict[str, Any] | None = None
    if role_evidence is not None:
        role = {
            "title_raw": title,
            "title_canonical": title,
            "title_confidence": 0.96,
            "is_current": True,
            "source_evidence": [role_evidence],
        }
        if re.search(r"\bfull[- ]time\b", role_evidence, flags=re.IGNORECASE):
            role["employment_type"] = "full_time"
        if re.search(r"\bremote\b", role_evidence, flags=re.IGNORECASE):
            role["location_raw"] = "Remote"
        if employer:
            role.update({
                "employer_raw": employer,
                "employer_canonical": employer,
                "employer_confidence": 0.95,
            })
        if "2021" in role_evidence:
            role.update({"start_date": "2021", "end_date": "present"})
        elif "2020" in role_evidence:
            role.update({"start_date": "2020", "end_date": "present"})

    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [role] if role else [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    skill_names = (
        ("Product Management", "User Research")
        if is_product_manager
        else (
            ("Go-to-market Strategy", "Customer Research")
            if is_product_marketing
            else ("Python", "FastAPI")
        )
    )
    for index, skill_name in enumerate(skill_names):
        evidence = _source_excerpt(source, skill_name)
        if evidence is None:
            continue
        extraction["skills"].append({
            "skill_raw": skill_name,
            "canonical_confidence": 0.98 - (index * 0.02),
            "proficiency_inferred": 0.9 - (index * 0.04),
            "proficiency_confidence": 0.9 - (index * 0.04),
            "years_mentioned": None,
            "context_snippets": [evidence],
            "source_evidence": [evidence],
        })

    if is_product_manager:
        achievement_evidence = _source_line(source, "improved activation", "24%")
    elif is_product_marketing:
        achievement_evidence = _source_line(source, "pipeline", "24%")
    else:
        achievement_evidence = (
            _source_line(source, "latency", "38%")
            or _source_line(source, "38%", "latency")
        )
    if achievement_evidence is not None:
        extraction["achievements"].append({
            "description": achievement_evidence,
            "metric_type": "percentage",
            "metric_value": 24 if (is_product_manager or is_product_marketing) else 38,
            "metric_unit": "%",
            "in_role_sequence": 1,
            "source_evidence": [achievement_evidence],
        })

    if "open-source maintainer" in lowered:
        evidence = _source_line(source, "open-source maintainer", "Latency Lab")
        if evidence:
            extraction["additional_evidence"].append({
                "category": "project",
                "text": "Open-source maintainer of the Latency Lab benchmark suite.",
                "details": {
                    "name": "Latency Lab",
                    "url": "https://example.test/latency-lab",
                },
                "source_evidence": [evidence],
            })

    preserved_lines: set[str] = set()
    for item in extraction["additional_evidence"]:
        if not isinstance(item, dict):
            continue
        preserved_lines.add(str(item.get("text") or "").strip())
        preserved_lines.update(
            str(value).strip()
            for value in item.get("source_evidence", [])
            if str(value).strip()
        )
    for line in source.splitlines():
        source_fact = line.strip().lstrip("- ").strip()
        if not source_fact or source_fact in preserved_lines:
            continue
        extraction["additional_evidence"].append({
            "category": "other",
            "text": source_fact,
            "details": {},
            "source_evidence": [source_fact],
        })
        preserved_lines.add(source_fact)
    return extraction


def _job_match(prompt: str = "") -> dict[str, Any]:
    lowered = prompt.lower()
    candidate_markers = (
        "career dna evidence:",
        "candidate goals:",
        "motivators:",
        "work style:",
        "constraints:",
        "salary floor:",
        "hidden strengths:",
        "structured career dna profile:",
    )
    marker_matches = [
        match
        for marker in candidate_markers
        if (match := _section_marker(lowered, marker)) is not None
    ]
    marker_positions = [match.start() for match in marker_matches]
    job_evidence = lowered[:min(marker_positions)] if marker_positions else lowered
    career_evidence = _section_value(lowered, "career dna evidence:", candidate_markers)
    structured_evidence = _section_value(
        lowered,
        "structured career dna profile:",
        candidate_markers,
    )
    candidate_evidence = f"{career_evidence}\n{structured_evidence}".strip()

    backend_signals = (
        r"\bbackend\b",
        r"\bplatform engineer(?:ing)?\b",
        r"\bsoftware engineer(?:ing)?\b",
        r"\bapi engineer(?:ing)?\b",
        r"\bsystems? engineer(?:ing)?\b",
    )
    technical_signals = (
        r"\bpython\b",
        r"\bfastapi\b",
        r"\bdjango\b",
        r"\bflask\b",
        r"\bjava\b",
        r"\b(?:golang|go language)\b",
        r"\bnode(?:\.js|js)?\b",
    )
    platform_signals = (
        r"\bapis?\b",
        r"\bmicroservices?\b",
        r"\bdistributed systems?\b",
        r"\bcloud\b",
        r"\bplatform\b",
        r"\breliability\b",
    )
    evidence_groups = (
        backend_signals,
        technical_signals,
        platform_signals,
    )
    backend_evidence_groups = sum(
        any(re.search(pattern, candidate_evidence) for pattern in group)
        for group in evidence_groups
    )
    has_candidate_evidence = bool(candidate_evidence.strip())
    mismatch = has_candidate_evidence and backend_evidence_groups < 2
    aligned_scores = {
        "skill_alignment": 92,
        "experience_relevance": 88,
        "career_narrative_fit": 82,
        "growth_trajectory": 78,
        "job_readiness": 90,
    }
    mismatch_scores = {
        "skill_alignment": 25,
        "experience_relevance": 20,
        "career_narrative_fit": 20,
        "growth_trajectory": 30,
        "job_readiness": 25,
    }
    supported_scores = mismatch_scores if mismatch else aligned_scores
    if not has_candidate_evidence:
        supported_scores = {}

    optional_scores = {
        "behavioral_fit": (80, _section_has_value(lowered, "work style:")),
        "motivational_alignment": (
            82,
            _section_has_value(lowered, "motivators:"),
        ),
        "cultural_fit": (
            72,
            _section_has_value(lowered, "work style:")
            and "company culture" in job_evidence,
        ),
        "financial_alignment": (
            80,
            _section_has_value(lowered, "salary floor:")
            and bool(re.search(r"(?:salary|compensation|pay range)", job_evidence)),
        ),
        "hidden_strengths": (
            85,
            _section_has_value(lowered, "hidden strengths:"),
        ),
        "retention_probability": (
            72,
            _section_has_value(lowered, "motivators:")
            and _section_has_value(lowered, "constraints:")
            and _section_has_value(lowered, "work style:"),
        ),
    }
    for name, (aligned_score, is_supported) in optional_scores.items():
        if is_supported:
            supported_scores[name] = max(15, aligned_score - (45 if mismatch else 0))

    dimensions = {}
    for name in MATCH_DIMENSIONS:
        if name in supported_scores:
            dimension_score = supported_scores[name]
            dimensions[name] = {
                "score": dimension_score,
                "rationale": (
                    f"Candidate evidence is relevant but weak for {name.replace('_', ' ')}."
                    if mismatch
                    else f"Candidate evidence supports {name.replace('_', ' ')}."
                ),
                "signal": (
                    "weak"
                    if mismatch
                    else ("strong" if dimension_score >= 70 else "moderate")
                ),
                "score_available": True,
            }
        else:
            dimensions[name] = {
                "score": 0,
                "rationale": (
                    f"No candidate and job evidence was provided for "
                    f"{name.replace('_', ' ')}."
                ),
                "signal": "unknown",
                "score_available": False,
            }

    supported_dimensions = [
        name for name, dimension in dimensions.items()
        if dimension["signal"] != "unknown"
    ]
    unknown_dimensions = [
        name for name in MATCH_DIMENSIONS if name not in supported_dimensions
    ]
    supported_weight = sum(
        MATCH_DIMENSION_WEIGHTS[name] for name in supported_dimensions
    )
    score = round(sum(
        dimensions[name]["score"] * weight
        for name, weight in MATCH_DIMENSION_WEIGHTS.items()
    ))
    tier = _match_tier(score)
    return {
        "job_title": "Senior Backend Platform Engineer",
        "company": "Acme Cloud",
        "overall_score": score,
        "tier": tier,
        "dimensions": dimensions,
        "top_3_reasons_to_apply": (
            ["Transferable communication experience"]
            if mismatch
            else (["Strong backend platform alignment"] if supported_dimensions else [])
        ),
        "top_3_risks": (
            ["Career DNA lacks backend engineering evidence"]
            if mismatch
            else ["Several match dimensions still need direct evidence"]
        ),
        "missing_data": [
            f"{name.replace('_', ' ')} evidence" for name in unknown_dimensions
        ],
        "evidence_coverage": {
            "percentage": round(supported_weight * 100),
            "supported_weight": round(supported_weight, 4),
            "supported_dimensions": supported_dimensions,
            "unknown_dimensions": unknown_dimensions,
        },
        # The provider reports its own confidence. JobMatch11DAgent applies the
        # deterministic evidence-coverage adjustment exactly once.
        "confidence": 0.9,
    }


def _section_has_value(text: str, marker: str) -> bool:
    value = _section_value(text, marker, (
        "career dna evidence:",
        "candidate goals:",
        "motivators:",
        "work style:",
        "constraints:",
        "salary floor:",
        "hidden strengths:",
        "structured career dna profile:",
    ))
    normalized = value.strip().strip("'\"").strip()
    return normalized not in {"", "[]", "{}", "none", "null", "unknown"}


def _section_value(text: str, marker: str, markers: tuple[str, ...]) -> str:
    match = _section_marker(text, marker)
    if match is None:
        return ""
    value = text[match.end():]
    next_positions = [
        candidate_match.start()
        for candidate_marker in markers
        if (candidate_match := _section_marker(value, candidate_marker)) is not None
    ]
    if next_positions:
        value = value[:min(next_positions)]
    return value.split("score all 11 dimensions and return json now.", 1)[0]


def _section_marker(text: str, marker: str) -> re.Match[str] | None:
    aliases = (
        (marker, "caller-provided salary preference:")
        if marker == "salary floor:"
        else (marker,)
    )
    matches = []
    for alias in aliases:
        label = alias.removesuffix(":")
        match = re.search(
            rf"{re.escape(label)}(?:\s+\([^\n)]*\))?\s*:",
            text,
            flags=re.IGNORECASE,
        )
        if match is not None:
            matches.append(match)
    return min(matches, key=lambda item: item.start()) if matches else None


def _match_tier(score: int) -> str:
    if score >= 85:
        return "Excellent"
    if score >= 70:
        return "Strong"
    if score >= 55:
        return "Good"
    return "Weak"


def _prompt_value(prompt: str, label: str, default: str) -> str:
    match = re.search(
        rf"(?:^|\n)\s*{re.escape(label)}\s*:\s*([^\n]+)",
        prompt,
        flags=re.IGNORECASE,
    )
    if not match:
        return default
    value = match.group(1).strip().strip("'\"")
    return value or default


def _json_prompt_value(prompt: str, key: str, default: str) -> str:
    match = re.search(
        rf"['\"]{re.escape(key)}['\"]\s*:\s*['\"]([^'\"]*)['\"]",
        prompt,
        flags=re.IGNORECASE,
    )
    return match.group(1).strip() if match and match.group(1).strip() else default


def _accepted_discovery_source(prompt: str) -> str | None:
    marker = "ACCEPTED discovery transcript (the only eligible evidence):"
    before, separator, transcript = prompt.rpartition(marker)
    if not separator or not before:
        return None
    try:
        records = json.loads(transcript.strip())
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(records, list):
        return None
    for record in records:
        if not isinstance(record, dict):
            continue
        source_id = record.get("accepted_interaction_id")
        answer = record.get("user_answer")
        if isinstance(source_id, str) and source_id and isinstance(answer, str) and answer:
            return source_id
    return None


def _discovery_leaf_values(path: str, value: Any) -> dict[str, Any]:
    if value is None or value in ("", [], {}):
        return {}
    if isinstance(value, dict):
        return {
            nested_path: nested_value
            for key, item in value.items()
            for nested_path, nested_value in _discovery_leaf_values(
                f"{path}.{key}" if path else key,
                item,
            ).items()
        }
    if isinstance(value, list):
        return {
            nested_path: nested_value
            for index, item in enumerate(value)
            for nested_path, nested_value in _discovery_leaf_values(
                f"{path}[{index}]",
                item,
            ).items()
        }
    return {path: value}


def _discovery_direct_quote(value: Any) -> str:
    if type(value) is bool:
        return "yes" if value else "no"
    return str(value)


def _discovery_extraction(prompt: str) -> dict[str, Any]:
    extraction = {
        "goals": {
            "target_role": "Staff Engineer",
            "target_timeline_months": 12,
            "target_industries": ["Fintech"],
            "target_companies": [],
            "target_locations": ["Remote"],
            "salary_floor_inr": None,
            "salary_floor_usd": None,
        },
        "motivators": {
            "primary": ["impact", "technical depth"],
            "drains": ["unclear ownership"],
            "mission_driven": True,
            "growth_vs_stability": "balanced",
        },
        "work_style": {
            "collaboration": "small_team",
            "structure": "mixed",
            "pace": "steady",
            "leadership_appetite": "ic",
            "remote_preference": "remote",
        },
        "risk_tolerance": "medium",
        "constraints": {
            "location_locked": False,
            "locations": ["Remote"],
            "open_to_relocation": False,
            "notice_period_days": 30,
            "industry_exclusions": [],
        },
        "hidden_strengths": ["Systems thinking"],
        "defining_story": "Led a difficult platform migration.",
        "confidence": 0.88,
    }
    source = _accepted_discovery_source(prompt)
    if source is not None:
        extraction["evidence"] = {
            path: {
                "source_interaction_id": source,
                "quote": _discovery_direct_quote(value),
            }
            for path, value in _discovery_leaf_values("", extraction).items()
            if path != "confidence"
        }
    return extraction


def completion_for(payload: dict[str, Any]) -> str:
    prompt = _messages_text(payload)
    lowered = prompt.lower()

    if "structured résumé extraction agent" in lowered or "structured resume extraction agent" in lowered:
        return json.dumps(_resume_extraction(prompt))
    if "unsupported_claims" in prompt:
        return json.dumps({"unsupported_claims": [], "risk_score": 0.05})
    if "bias_detected" in prompt:
        return json.dumps({"bias_detected": False, "risk_score": 0.02, "reason": "none"})
    if "contradiction" in lowered and "risk_score" in lowered:
        return json.dumps({"contradiction": False, "risk_score": 0.03})
    if "job match intelligence engine" in lowered:
        return json.dumps(_job_match(prompt))
    if "synthesis engine" in lowered:
        weak_result = bool(re.search(
            r"['\"]tier['\"]\s*:\s*['\"]weak['\"]",
            lowered,
        ))
        return json.dumps({
            "summary": (
                "The available Career DNA evidence is incomplete for this match."
                if weak_result
                else "The Career DNA evidence indicates a strong match."
            ),
            "reasoning": (
                "Technical evidence is present, but several dimensions remain unknown."
                if weak_result
                else "The role, skills, and trajectory evidence are aligned."
            ),
            "evidence": ["Python platform experience", "Measured delivery impact"],
            "confidence_note": "Confidence is limited by missing direct evidence.",
        })
    if "research agent" in lowered:
        return json.dumps({
            "findings": "Career DNA and trajectory evidence support the transition.",
            "key_insights": ["Backend depth is transferable", "Close one architecture gap"],
            "data_points": [{"label": "Evidence sources", "value": "3"}],
            "confidence": 0.82,
            "data_quality": "high",
            "caveats": [],
        })
    if "interview answer evaluator" in lowered:
        role = _prompt_value(prompt, "Role", "target role")
        return json.dumps({
            "feedback": (
                f"Your {role} answer gives a measurable outcome and clear ownership. "
                "Add the initial constraint, your decision trade-off, and the result's business impact."
            ),
            "strengths": ["Uses a specific measured result", "Shows direct ownership"],
            "improvements": [
                "State the situation and constraint first",
                "Explain why you selected that approach",
            ],
            "suggested_answer_structure": (
                "Situation and constraint; your decision and actions; measured technical and business result."
            ),
            "score": 84,
            "confidence": 0.9,
        })
    if "senior interview coach" in lowered:
        role = _prompt_value(prompt, "Role", "target role")
        company = _prompt_value(prompt, "Company", "Target Company")
        return json.dumps({
            "company": company,
            "role": role,
            "interview_style": {
                "format": "Technical depth followed by behavioral evidence",
                "culture_emphasis": "Ownership and clear trade-offs",
                "known_for": ["platform reliability", "customer impact"],
                "red_flags_they_look_for": [
                    "Unverified impact claims",
                    "Decisions without trade-off reasoning",
                ],
            },
            "predicted_questions": {
                "technical": [
                    {
                        "question": "How did you diagnose and reduce API latency by 38%?",
                        "why_asked": "Tests evidence-backed systems depth",
                        "strong_answer_hints": "Explain baseline, bottleneck, decision, and measured result",
                    },
                    {
                        "question": "How do you design idempotent retries for asynchronous workloads?",
                        "why_asked": "Tests production reliability judgment",
                        "strong_answer_hints": "Cover keys, failure modes, backoff, and observability",
                    },
                    {
                        "question": "Which database trade-offs matter most for a high-volume risk API?",
                        "why_asked": "Tests data-system decision quality",
                        "strong_answer_hints": "Compare consistency, indexing, latency, and operations",
                    },
                ],
                "system_design": [
                    {
                        "question": f"Design a reliable API platform for a fast-growing {role} team.",
                        "scope": "Reliability, scale, and observability",
                        "key_components": ["API gateway", "service boundaries", "telemetry"],
                    },
                    {
                        "question": "Design a transaction-risk workflow that survives partial dependency failures.",
                        "scope": "Durable processing and graceful degradation",
                        "key_components": ["queue", "idempotency store", "dead-letter handling"],
                    },
                ],
                "behavioral": [
                    {
                        "question": "Tell me about a platform decision you changed after new evidence.",
                        "competency": "Judgment",
                        "star_framework": "Context, evidence, changed decision, outcome",
                    },
                    {
                        "question": "Describe a time you aligned teams around an ambiguous technical requirement.",
                        "competency": "Cross-functional influence",
                        "star_framework": "Stakeholders, ambiguity, alignment action, result",
                    },
                    {
                        "question": "Tell me about a production failure you owned and what changed afterward.",
                        "competency": "Ownership",
                        "star_framework": "Incident, response, learning, durable prevention",
                    },
                ],
                "role_specific": [
                    {
                        "question": "How would you raise engineering quality across multiple teams?",
                        "context": "Staff-level influence",
                    },
                    {
                        "question": "How would you choose the first platform investment for this role?",
                        "context": "Prioritization with incomplete information",
                    },
                ],
            },
            "candidate_hot_spots": [
                {
                    "area": "Quantified platform impact",
                    "likely_probe": "How the 38% improvement was measured",
                    "prep_move": "Prepare the baseline, method, and verification evidence",
                },
                {
                    "area": "Cross-team technical influence",
                    "likely_probe": "Which teams adopted the candidate's platform decisions",
                    "prep_move": "Prepare one example with stakeholders and a measured outcome",
                },
            ],
            "questions_to_ask": [
                "Which platform outcome matters most in the first six months?",
                "How are technical decisions shared across teams?",
                "What evidence defines success for this role?",
            ],
            "prep_plan": {
                "day_minus_2": ["Rehearse the latency story with technical trade-offs"],
                "day_minus_1": ["Practice the platform design aloud"],
                "day_of": ["Review evidence and questions for the panel"],
            },
            "confidence": 0.88,
        })
    if "job genie's mentor" in lowered:
        current_role = _json_prompt_value(prompt, "current_role", "your current role")
        target_role = _json_prompt_value(prompt, "target_role", "your target role")
        if "which cross-team evidence should i add next" in lowered:
            return json.dumps({
                "response": (
                    "Add one cross-team platform initiative with the baseline, stakeholders, "
                    "your technical decisions, and the measured outcome. Connect that scope to "
                    "your existing 38% latency evidence so the progression is explicit."
                ),
                "follow_up_questions": [
                    "Which partner team can verify your decision-making and outcome?"
                ],
                "insights_discovered": [],
                "confidence": 0.89,
            })
        return json.dumps({
            "response": (
                f"For your move from {current_role} to {target_role}, lead with the Python "
                "platform work and the measured 38% latency improvement. Which staff-level "
                "scope have you already owned across teams?"
            ),
            "follow_up_questions": [
                "Which staff-level scope have you already owned across teams?"
            ],
            "insights_discovered": [],
            "confidence": 0.87,
        })
    if "depth over breadth" in lowered and "career strategist" in lowered:
        return (
            "Lead with the measured 38% API-latency improvement from your Career "
            "DNA, then show how the decision influenced teams beyond your own. "
            "Which partner team can verify your technical judgment and outcome?"
        )
    if "career planning agent" in lowered:
        target_role = _json_prompt_value(prompt, "target_role", "target role")
        return json.dumps({
            "steps": [
                {
                    "step": 1,
                    "action": "Document two cross-team platform decisions with measured outcomes",
                    "rationale": f"Creates evidence for {target_role} scope",
                },
                {
                    "step": 2,
                    "action": "Close one distributed-systems design gap through a production project",
                    "rationale": "Builds role-relevant technical depth",
                },
            ],
            "confidence": 0.86,
        })
    if "turning coaching conversations into battle-tested execution plans" in lowered:
        return json.dumps({
            "title": "Staff Engineer evidence plan",
            "horizon": "30 days",
            "summary": (
                "Turn the existing platform-delivery evidence into a verifiable "
                "Staff Engineer scope narrative."
            ),
            "action_points": [
                {
                    "title": "Document one cross-team platform decision",
                    "why": (
                        "The Career DNA proves backend delivery impact but needs "
                        "clear evidence of influence beyond one team."
                    ),
                    "how": (
                        "Write a one-page case study covering the baseline, partner "
                        "teams, your decision, trade-offs, and measured result."
                    ),
                    "done_when": (
                        "A reviewer can identify the decision, your ownership, "
                        "affected teams, and the verified outcome."
                    ),
                    "due_date": "2026-08-08",
                    "status": "pending",
                }
            ],
        })
    if "career forecasting agent" in lowered:
        target_role = _prompt_value(prompt, "Target role", "Staff Engineer")
        return json.dumps({
            "current_state": {
                "role": "Senior Backend Engineer",
                "seniority": "senior",
                "trajectory_velocity": "normal",
                "career_stage": "growth",
            },
            "forecast_paths": [{
                "path_name": f"Evidence-led path to {target_role}",
                "probability": 0.76,
                "milestones": [
                    {"year": 1, "role": target_role, "key_investment": "Cross-team technical leadership"}
                ],
                "required_skills": ["Distributed systems design", "Technical influence"],
                "biggest_risk": "Insufficient evidence of impact beyond one team",
            }],
            "highest_leverage_move": (
                "Own one cross-team platform initiative and record the baseline, decisions, and outcome."
            ),
            "data_confidence": 0.78,
            "comparable_trajectories": "Career DNA evidence only; external comparison data unavailable",
        })
    if "compensation intelligence specialist" in lowered:
        role = _prompt_value(prompt, "Target role", "Senior Backend Engineer")
        location = _prompt_value(prompt, "Location", "India")
        return json.dumps({
            "target_role": role,
            "location": location,
            "seniority": "senior",
            "market_data": {
                "p25": "30 LPA",
                "p50_median": "38 LPA",
                "p75": "46 LPA",
                "p90_top": "55 LPA",
                "data_source": "Model knowledge; validate against current offers",
                "data_year": "2026",
                "confidence": 0.72,
            },
            "candidate_position": {
                "current_ctc": None,
                "estimated_percentile": "unknown",
                "vs_market": "at_market",
                "gap_to_median": None,
            },
            "peer_company_bands": [],
            "negotiation_strategy": {
                "floor": "Validate after current compensation is supplied",
                "target": "38-46 LPA",
                "stretch": "46-55 LPA for broader staff scope",
                "levers": ["Role scope", "Equity", "Remote flexibility"],
                "red_flags": ["Unclear variable-pay terms"],
                "script": "Anchor the discussion in role scope and verified market bands.",
            },
            "equity_analysis": {
                "summary": "Compare vesting-adjusted value, not headline grant value.",
                "vesting_watch": "Confirm cliff and refresh policy.",
            },
        })
    if "non-linear career strategist" in lowered:
        current_role = _prompt_value(prompt, "Current role", "Senior Backend Engineer")
        return json.dumps({
            "current_role": current_role,
            "linear_path": {
                "next_step": "Staff Platform Engineer",
                "timeline": "12-18 months",
                "competition_level": "medium",
                "why_consider_alternatives": "Adjacent paths may use platform influence sooner.",
            },
            "alternate_paths": [{
                "path_name": "Developer Productivity Lead",
                "category": "skill_led",
                "description": "Lead internal platforms and developer experience across teams.",
                "why_this_candidate": "Python platform delivery and measurable reliability impact.",
                "skill_delta": ["Developer experience measurement"],
                "timeline_to_viable": "6-12 months",
                "salary_comparison": "Comparable to the linear staff path",
                "competition_level": "medium",
                "first_move": "Own one cross-team developer productivity baseline.",
                "confidence": 0.8,
            }],
            "recommended_path": "Developer Productivity Lead",
            "warning": "Validate interest in internal-platform users before committing.",
        })
    if "extract structured career intelligence" in lowered:
        return json.dumps(_discovery_extraction(prompt))
    if "career discovery coach" in lowered:
        return "That gives me a useful picture. What kind of work would make your next role feel worthwhile?"
    if "analyze career signals" in lowered:
        return json.dumps({
            "work_style": {"value": "deep_focus", "confidence": 0.82},
            "learning_agility": {"value": 0.84, "confidence": 0.78},
        })
    if "generate" in lowered and "job listings" in lowered:
        return json.dumps([{
            "title": "Senior Backend Platform Engineer",
            "company": "Acme Cloud",
            "location": "Remote",
            "date_posted": "1 hour ago",
            "salary": "35-45 LPA",
            "description": "Build Python and FastAPI platform services.",
            "apply_url": "https://example.test/jobs/backend-platform",
            "source": "linkedin",
        }])
    if "map this raw skill" in lowered:
        return json.dumps({"canonical_id": "skill:python", "confidence": 0.9})
    if "classify this brain request" in lowered:
        return "job_match"
    if "return a json object" in lowered or "respond with json" in lowered:
        return json.dumps({"status": "ok"})
    return json.dumps({"status": "ok", "message": "Fake provider response"})


class FakeAIHandler(BaseHTTPRequestHandler):
    server_version = "CareerIntelligenceFakeAI/1.0"

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if self.path == "/requests":
            expected_token = getattr(self.server, "inspection_token", "")
            provided_token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            if expected_token and not hmac.compare_digest(provided_token, expected_token):
                self._send_json(403, {"error": "forbidden"})
                return
            self._send_json(200, {
                "requests": list(getattr(self.server, "requests", [])),
            })
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802
        expected_key = getattr(self.server, "api_key", "")
        authorization = self.headers.get("Authorization", "").removeprefix("Bearer ")
        provided_key = self.headers.get("x-api-key", "") or authorization
        if expected_key and not hmac.compare_digest(provided_key, expected_key):
            self._send_json(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid_json"})
            return

        requests = getattr(self.server, "requests", None)
        if isinstance(requests, list):
            requests.append({
                "path": self.path,
                "model": payload.get("model"),
                "prompt": _messages_text(payload),
            })

        if self.path.endswith("/chat/completions"):
            text = completion_for(payload)
            self._send_json(200, {
                "id": "chatcmpl-fake",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80},
            })
            return

        if self.path.endswith("/messages"):
            text = completion_for(payload)
            self._send_json(200, {
                "id": "msg_fake",
                "type": "message",
                "role": "assistant",
                "model": payload.get("model", "fake-model"),
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 120, "output_tokens": 80},
            })
            return

        if self.path.endswith("/embeddings"):
            dimensions = int(payload.get("dimensions") or 1536)
            inputs = payload.get("input", [])
            if isinstance(inputs, str):
                inputs = [inputs]
            self._send_json(200, {
                "object": "list",
                "data": [
                    {"object": "embedding", "index": index, "embedding": [0.01] * dimensions}
                    for index, _ in enumerate(inputs)
                ],
                "model": payload.get("model", "fake-embedding-model"),
                "usage": {"prompt_tokens": 5, "total_tokens": 5},
            })
            return

        self._send_json(404, {"error": "not_found"})

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        return


def create_server(host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), FakeAIHandler)
    server.requests = []
    server.inspection_token = os.environ.get("FAKE_AI_INSPECTION_TOKEN", "")
    server.api_key = os.environ.get("FAKE_AI_API_KEY", "")
    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    server = create_server(args.host, args.port)
    print(f"fake-ai-ready http://{args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
