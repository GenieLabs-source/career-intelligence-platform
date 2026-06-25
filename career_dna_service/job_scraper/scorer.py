from __future__ import annotations

"""
Job scorer — mirrors the n8n "AI Job Scorer" code node, but uses Career DNA
from Neo4j instead of a hardcoded profile.

Scoring dimensions (simple keyword-based, not the full 11D match):
  - Role title match       (25 pts per keyword hit)
  - Core skill coverage    (8 pts per skill found in description)
  - Location preference    (10 pts per location match)
  - B2B/SaaS relevance     (15 pts)
  - Experience level fit   (±10 pts)
  - Must-avoid penalty     (−30 pts per junior keyword in title)
"""

import re
from typing import Any

from .models import ParsedJob, ScoredJob, ContactInfo


def score_job(
    job: ParsedJob,
    career_dna: dict[str, Any],
    contact: ContactInfo | None = None,
) -> ScoredJob:
    """
    Score a job against a candidate's Career DNA.

    career_dna keys (from Career DNA graph):
      - role_keywords: list[str]
      - core_skills: list[str]
      - preferred_locations: list[str]
      - must_avoid: list[str]
      - experience_years: int
    """
    role_keywords      = career_dna.get("role_keywords", _DEFAULT_PROFILE["role_keywords"])
    core_skills        = career_dna.get("core_skills", _DEFAULT_PROFILE["core_skills"])
    preferred_locations = career_dna.get("preferred_locations", _DEFAULT_PROFILE["preferred_locations"])
    must_avoid         = career_dna.get("must_avoid", _DEFAULT_PROFILE["must_avoid"])
    experience_years   = int(career_dna.get("experience_years", _DEFAULT_PROFILE["experience_years"]))

    title       = job.title.lower()
    description = job.description.lower()
    location    = job.location.lower()

    score = 0
    match_reasons: list[str] = []
    red_flags: list[str] = []

    for term in must_avoid:
        if term in title:
            score -= 30
            red_flags.append(f"Contains '{term}' — below experience level")

    for kw in role_keywords:
        if kw.lower() in title:
            score += 25
            match_reasons.append(f"Title matches: {kw}")

    for skill in core_skills:
        if skill.lower() in description:
            score += 8
            match_reasons.append(f"Requires: {skill}")

    for loc in preferred_locations:
        if loc.lower() in location:
            score += 10
            match_reasons.append(f"Location match: {loc}")

    if any(k in description for k in ("b2b", "saas", "enterprise")):
        score += 15
        match_reasons.append("B2B/SaaS experience required")

    exp_match = re.search(r'(\d+)\+?\s*years?', description, re.I)
    if exp_match:
        required = int(exp_match.group(1))
        if 5 <= required <= experience_years + 2:
            score += 10
            match_reasons.append(f"Experience level fits ({required}+ years)")
        elif required > experience_years + 3:
            red_flags.append(f"May require more experience ({required}+ years)")

    score = max(0, min(score, 100))

    quality = "Low"
    if score >= 70:
        quality = "High"
    elif score >= 50:
        quality = "Medium"

    return ScoredJob(
        **job.model_dump(),
        match_score=score,
        match_quality=quality,
        match_reasons=" | ".join(match_reasons) if match_reasons else "",
        red_flags=" | ".join(red_flags) if red_flags else "None",
        contact=contact,
    )


# ── Default profile (used when no Career DNA is loaded) ────────────────────────
_DEFAULT_PROFILE: dict[str, Any] = {
    "role_keywords": [
        "marketing manager", "growth marketing", "product marketing",
        "demand generation", "gtm", "brand manager", "senior marketing",
        "marketing lead", "head of marketing", "vp marketing",
    ],
    "core_skills": [
        "go-to-market", "gtm strategy", "growth marketing", "demand generation",
        "product marketing", "brand positioning", "performance marketing",
        "marketing automation", "b2b marketing", "hubspot", "salesforce",
    ],
    "preferred_locations": ["remote", "india", "hybrid", "bangalore", "mumbai"],
    "must_avoid": ["junior", "associate", "intern", "fresher"],
    "experience_years": 8,
}
